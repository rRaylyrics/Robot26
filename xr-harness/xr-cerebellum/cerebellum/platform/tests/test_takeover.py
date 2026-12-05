"""POST /takeover（模型驱动 ⇄ 人工遥操，可逆切换）的端点语义。

只对活动 model run 有效：空闲 / manual run 一律 409。未接管时受理接管：
落接管哨兵（/tmp/vla_takeover_<task_id>）、相位推进到 requested，快照直
播相位（运动环原地悬停后由 run 线程翻 active）。requested/active 再点 =
取消接管：撤哨兵 / STOP 遥操，悬停中的运动环无缝恢复模型驱动；failed 后
允许重试。已接管（active）的 run 终止时不 SafeStop——驱动权在操作员手
上，遥操由收尾统一释放。
"""

from __future__ import annotations

import os
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent  # cerebellum/platform
sys.path.insert(0, str(ROOT))
# server.py 按部署路径 import motion_pb2；本地开发没有 /opt/xr-cerebellum/motion,
# 与 test_execution_scheme_settings.py 同款把仓库内 motion 目录追加进搜索路径。
sys.path.append(str(ROOT.parent / "motion"))

import server  # noqa: E402
import motion_loop  # noqa: E402
from domains import takeover as takeover_domain  # noqa: E402


class TakeoverSentinelTests(unittest.TestCase):
    """motion_loop 侧的接管哨兵：与停止哨兵同权——暂停等待立即放行、
    takeover_requested 判定只在哨兵存在时成立。"""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.pause = Path(self.tmpdir.name) / "pause"
        self.stop = Path(self.tmpdir.name) / "stop"
        self.takeover = Path(self.tmpdir.name) / "takeover"

    def test_none_takeover_file_never_requests(self):
        self.assertFalse(motion_loop.takeover_requested(None))

    def test_takeover_requested_only_when_file_exists(self):
        self.assertFalse(motion_loop.takeover_requested(self.takeover))
        self.takeover.touch()
        self.assertTrue(motion_loop.takeover_requested(self.takeover))

    def test_pause_wait_exits_immediately_on_takeover(self):
        self.pause.touch()
        self.takeover.touch()
        # 哨兵在 → 暂停等待立刻放行（返回 True = 「需要退出循环」）
        self.assertTrue(
            motion_loop.wait_while_paused(self.pause, self.stop, 1, self.takeover))

    def test_pause_wait_still_exits_immediately_on_stop(self):
        self.pause.touch()
        self.stop.touch()
        self.assertTrue(
            motion_loop.wait_while_paused(self.pause, self.stop, 1, self.takeover))

    def test_no_pause_file_no_wait(self):
        self.assertFalse(
            motion_loop.wait_while_paused(None, self.stop, 1, self.takeover))
        self.assertFalse(
            motion_loop.wait_while_paused(self.pause, self.stop, 1, self.takeover))


class TakeoverEndpointTests(unittest.TestCase):
    def setUp(self):
        self._active_saved = dict(server._active)
        self._takeover_saved = dict(server._takeover)
        self._runs_tmp = tempfile.TemporaryDirectory()
        self._runs_patch = mock.patch.object(
            server, "RUNS_ROOT", self._runs_tmp.name)
        self._runs_patch.start()

    def tearDown(self):
        server._takeover_trajectory_stop("t-1", "test_cleanup")
        self._runs_patch.stop()
        self._runs_tmp.cleanup()
        server._active.clear()
        server._active.update(self._active_saved)
        server._takeover.clear()
        server._takeover.update(self._takeover_saved)
        task_id = self._active_saved.get("task_id") or "n-a"
        for path in (f"/tmp/vla_takeover_{task_id}", "/tmp/vla_takeover_t-1",
                     f"/tmp/vla_takeover_hold_{task_id}",
                     "/tmp/vla_takeover_hold_t-1",
                     f"/tmp/vla_takeover_pause_owner_{task_id}",
                     "/tmp/vla_takeover_pause_owner_t-1",
                     f"/tmp/vla_pause_{task_id}", "/tmp/vla_pause_t-1",
                     "/tmp/vla_stop_t-1"):
            try:
                os.remove(path)
            except OSError:
                pass

    def _start_model_run(self, scheme="model", run_mode="joint"):
        with server._state_lock:
            server._active["instruction"] = "pick the cube"
            server._active["task_id"] = "t-1"
            server._active["run_mode"] = run_mode
            server._active["execution_scheme"] = scheme
        with server._state_lock:
            server._takeover["task_id"] = None
            server._takeover["phase"] = "idle"
            server._takeover["error"] = None
            server._takeover["source"] = None
            server._takeover["session_id"] = None
            server._takeover["requested_at"] = None
            server._takeover["active_at"] = None

    def test_idle_run_rejected(self):
        payload, code = server._takeover_payload()
        self.assertEqual(code, 409)
        self.assertIn("no active task", payload["error"])

    def test_manual_run_rejected(self):
        self._start_model_run(scheme="manual", run_mode="watcher")
        payload, code = server._takeover_payload()
        self.assertEqual(code, 409)
        self.assertFalse(payload["ok"])
        self.assertIn("模型驱动", payload["error"])

    def test_model_run_accepted_and_sentinel_landed(self):
        self._start_model_run()
        payload, code = server._takeover_payload()
        self.assertEqual(code, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["takeover"], "requested")
        self.assertEqual(payload["task_id"], "t-1")
        # 接管哨兵已落（运动环抢占门/拍边界消费它）
        self.assertTrue(os.path.exists("/tmp/vla_takeover_t-1"))
        # requested 全阶段复用统一 pause 哨兵暂停 Watcher；owner 表明
        # 正式接管/取消/失败时应自动恢复，而非用户手动暂停。
        self.assertTrue(os.path.exists("/tmp/vla_pause_t-1"))
        self.assertTrue(os.path.exists(
            "/tmp/vla_takeover_pause_owner_t-1"))
        # _takeover 相位推进，快照直播
        self.assertEqual(server._takeover["phase"], "requested")
        snap = server._snapshot()
        self.assertEqual(snap["takeover"]["phase"], "requested")
        self.assertEqual(snap["takeover"]["source"], "web")
        self.assertTrue(snap["takeover"]["session_id"].startswith("takeover-"))
        self.assertIsNotNone(snap["takeover"]["requested_at_unix_ms"])
        self.assertIsNone(snap["takeover"]["active_at_unix_ms"])
        events = [json.loads(line) for line in Path(
            self._runs_tmp.name, "t-1", "takeover.jsonl"
        ).read_text(encoding="utf-8").splitlines()]
        self.assertEqual(events[-1]["event"], "takeover_requested")
        self.assertEqual(events[-1]["source"], "web")

    def test_replay_mode_requires_second_button_confirmation(self):
        self._start_model_run()
        with server._state_lock:
            server._active["takeover_replay"] = True
        replay_control_status = {
            "ok": True,
            "active": True,
            "cursor_index": 4.0,
            "cursor_total": 5,
            "cursor_fraction": 1.0,
            "axis": 0.0,
            "direction": "hold",
            "speed": 0.0,
            "at_earliest": False,
            "at_latest": True,
            "trajectory_point_count": 5,
            "trajectory_generation": 1,
            "error": "",
        }
        with mock.patch.object(server, "_platform_replay_follow",
                                  return_value={"ok": True}), \
                mock.patch.object(server, "_takeover_wait_for_motion_hold",
                                  return_value=True), \
                mock.patch.object(server, "_platform_replay_control_start",
                                  return_value=replay_control_status):
            payload, code = server._takeover_payload(source="web")
        self.assertEqual(code, 200)
        self.assertEqual(payload["takeover"], "replay")
        self.assertEqual(server._takeover["phase"], "replay")
        self.assertEqual(server._takeover["replay_cursor_index"], 4.0)
        self.assertEqual(server._takeover["replay_trajectory_point_count"], 5)
        # The replay phase owns the takeover sentinel so an in-flight VLA chunk
        # is preempted before the motion-side trajectory worker starts.
        self.assertTrue(os.path.exists("/tmp/vla_takeover_t-1"))
        # A second button click confirms the selected cursor and enters the
        # existing requested -> active handoff path.
        stop_status = {**replay_control_status, "active": False}
        with mock.patch.object(server, "_platform_replay_follow", return_value={"ok": True}), \
                mock.patch.object(server, "_platform_replay_control_stop",
                               return_value=stop_status):
            payload, code = server._takeover_payload(source="physical_button")
        self.assertEqual(code, 200)
        self.assertEqual(payload["takeover"], "requested")
        self.assertTrue(os.path.exists("/tmp/vla_takeover_t-1"))

    def test_replay_follow_uses_rap_target_configuration(self):
        trajectory = SimpleNamespace(client=SimpleNamespace(follow_config=None), control=None)
        config = {"inputs": ["slave_left", "slave_right"]}
        with mock.patch.object(takeover_domain, "_platform_trajectory", return_value=trajectory), \
             mock.patch.object(server, "_rap_control_plan", return_value=config):
            result = server._platform_replay_follow(True)
        self.assertTrue(result["ok"])
        self.assertEqual(trajectory.client.follow_config, config)

    def test_replay_worker_failure_releases_handoff_and_surfaces_error(self):
        self._start_model_run()
        Path("/tmp/vla_takeover_t-1").touch()
        self.assertTrue(server._takeover_pause_for_handoff("t-1"))
        with server._state_lock:
            server._takeover["task_id"] = "t-1"
            server._takeover["phase"] = "replay"
            server._takeover["replay_control_active"] = True
        stop = threading.Event()
        with mock.patch.object(
                takeover_domain, "_platform_replay_control_update",
                side_effect=RuntimeError("replay is not active")), \
                mock.patch.object(
                    takeover_domain, "_platform_replay_status",
                    return_value={"active": False,
                                  "error": "RuntimeError: motion transport failed"}), \
                mock.patch.object(
                    takeover_domain, "_platform_replay_follow",
                    return_value={"ok": True}) as follow:
            thread = threading.Thread(
                target=server._takeover_replay_axis_sender,
                args=("t-1", stop), daemon=True)
            thread.start()
            thread.join(timeout=1)
        self.assertFalse(thread.is_alive())
        self.assertEqual(server._takeover["phase"], "failed")
        self.assertIn("motion transport failed", server._takeover["error"])
        self.assertFalse(server._takeover["replay_control_active"])
        self.assertFalse(os.path.exists("/tmp/vla_takeover_t-1"))
        self.assertFalse(os.path.exists("/tmp/vla_pause_t-1"))
        follow.assert_called_once_with(False)

    def test_replay_worker_failure_keeps_model_paused_if_follow_restore_fails(self):
        self._start_model_run()
        Path("/tmp/vla_takeover_t-1").touch()
        self.assertTrue(server._takeover_pause_for_handoff("t-1"))
        with server._state_lock:
            server._takeover["task_id"] = "t-1"
            server._takeover["phase"] = "replay"
            server._takeover["replay_control_active"] = True
        stop = threading.Event()
        with mock.patch.object(
                takeover_domain, "_platform_replay_control_update",
                side_effect=RuntimeError("replay is not active")), \
                mock.patch.object(
                    takeover_domain, "_platform_replay_status",
                    return_value={"active": False,
                                  "error": "RuntimeError: motion transport failed"}), \
                mock.patch.object(
                    takeover_domain, "_platform_replay_follow",
                    return_value={"ok": False,
                                  "error": "follow restore unavailable"}):
            thread = threading.Thread(
                target=server._takeover_replay_axis_sender,
                args=("t-1", stop), daemon=True)
            thread.start()
            thread.join(timeout=1)
        self.assertFalse(thread.is_alive())
        self.assertEqual(server._takeover["phase"], "replay")
        self.assertIn("follow restore unavailable", server._takeover["error"])
        self.assertFalse(server._takeover["replay_control_active"])
        self.assertTrue(os.path.exists("/tmp/vla_takeover_t-1"))
        self.assertTrue(os.path.exists("/tmp/vla_pause_t-1"))

    def test_cancel_during_requested_restores_model(self):
        # 交接进行中再点 = 取消接管：撤哨兵、相位回 idle——运动环（悬停中）
        # 下一拍边界无缝回模型驱动。
        self._start_model_run()
        server._takeover_payload()
        payload, code = server._takeover_payload()
        self.assertEqual(code, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["takeover"], "cancelled")
        self.assertFalse(os.path.exists("/tmp/vla_takeover_t-1"))
        self.assertFalse(os.path.exists("/tmp/vla_pause_t-1"))
        self.assertFalse(os.path.exists(
            "/tmp/vla_takeover_pause_owner_t-1"))
        self.assertEqual(server._takeover["phase"], "idle")
        self.assertIsNone(server._takeover["task_id"])

    def test_preexisting_manual_pause_is_not_removed_by_handoff_cancel(self):
        self._start_model_run()
        Path("/tmp/vla_pause_t-1").touch()
        server._takeover_payload()
        self.assertFalse(os.path.exists(
            "/tmp/vla_takeover_pause_owner_t-1"))
        server._takeover_payload()  # cancel requested
        self.assertTrue(os.path.exists("/tmp/vla_pause_t-1"))

    def test_resume_during_requested_waits_until_handoff_finishes(self):
        self._start_model_run()
        server._takeover_payload()
        payload, code = server._resume_payload()
        self.assertEqual(code, 200)
        self.assertTrue(payload["paused"])
        self.assertIn("按钮请求交权", payload["detail"])
        self.assertTrue(os.path.exists("/tmp/vla_pause_t-1"))
        # 正式接管时由 owner 精确撤销联动暂停。
        self.assertTrue(server._takeover_resume_after_handoff("t-1"))
        self.assertFalse(os.path.exists("/tmp/vla_pause_t-1"))

    def test_cancel_while_active_stops_teleop_and_resumes(self):
        # 已接管再点 = 取消接管：STOP 厂商遥操（owner 校验）、撤哨兵——悬停中
        # 的运动环无缝夺回驱动权（元数据记账 best-effort，单测 mock 掉）。
        self._start_model_run()
        with server._state_lock:
            server._takeover["task_id"] = "t-1"
            server._takeover["phase"] = "active"
            server._takeover["error"] = None
        with mock.patch.object(server, "_teleop_stop", return_value=True) as teleop_stop, \
                mock.patch.object(server, "_run_meta_patch"), \
                mock.patch.object(takeover_domain.agent_announce, "announce") as announce:
            payload, code = server._takeover_payload()
        self.assertEqual(code, 200)
        self.assertEqual(payload["takeover"], "resumed_model")
        teleop_stop.assert_called_once_with("cancel takeover run t-1", task_id="t-1",
                                           retry_release=True)
        self.assertEqual(server._takeover["phase"], "idle")
        announce.assert_called_once_with({"path": "task.takeover.returned"}, actor="operator",
                                         source="web", task_id="t-1")

    def test_cancel_stop_failure_keeps_model_suspended(self):
        # 厂商 STOP 失败时绝不撤接管哨兵，否则模型与遥操会
        # 同时抢机械臂驱动权。保留 active，再点即重试 STOP。
        self._start_model_run()
        takeover_path = "/tmp/vla_takeover_t-1"
        Path(takeover_path).touch()
        with server._state_lock:
            server._takeover["task_id"] = "t-1"
            server._takeover["phase"] = "active"
            server._takeover["error"] = None
        with mock.patch.object(server, "_teleop_stop", return_value=False), \
                mock.patch.object(server, "_run_meta_patch") as meta, \
                mock.patch.object(takeover_domain.agent_announce, "announce") as announce:
            payload, code = server._takeover_payload()
        self.assertEqual(code, 409)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["takeover"], "active")
        self.assertEqual(server._takeover["phase"], "active")
        self.assertTrue(os.path.exists(takeover_path))
        meta.assert_not_called()
        announce.assert_not_called()

    def test_failed_phase_allows_retry(self):
        # 遥操拉起失败后（相位 failed，模型已自动恢复驱动）可再次接管。
        self._start_model_run()
        with server._state_lock:
            server._takeover["task_id"] = "t-1"
            server._takeover["phase"] = "failed"
            server._takeover["error"] = "boom"
        payload, code = server._takeover_payload()
        self.assertEqual(code, 200)
        self.assertEqual(payload["takeover"], "requested")
        self.assertTrue(os.path.exists("/tmp/vla_takeover_t-1"))

    def test_vla_only_model_run_also_accepted(self):
        # run_mode=vla 无 watcher——接管后人工阶段靠终止哨兵收尾，同样允许接管
        self._start_model_run(run_mode="vla")
        payload, code = server._takeover_payload()
        self.assertEqual(code, 200)
        self.assertTrue(payload["ok"])

    def test_terminate_after_takeover_skips_safestop(self):
        # 接管完成（active 相位）后终止：驱动权在操作员遥操会话上，平台不再
        # 对它的机械臂下 SafeStop——与 watcher-only 同理（执行方案直播保持
        # model 不变，SafeStop 判断看接管相位）。
        self._start_model_run()
        with server._state_lock:
            server._takeover["task_id"] = "t-1"
            server._takeover["phase"] = "active"
        with mock.patch.object(server, "_stop_payload") as stop:
            payload, code = server._terminate_payload("finished")
        self.assertEqual(code, 200)
        stop.assert_not_called()
        self.assertIsNone(payload["safe_stop"])
        # 停止哨兵照常落（watcher 收尾记账靠它）
        self.assertTrue(os.path.exists("/tmp/vla_stop_t-1"))

    def test_terminate_during_requested_cancels_handoff_and_skips_safestop(self):
        # 交接中终止：撤接管请求，防 run 线程终止后还启遥操；
        # 模型环已将哨兵视为抢占门，不再并发 SafeStop 去抢厂商交接。
        self._start_model_run()
        server._takeover_payload()
        self.assertTrue(os.path.exists("/tmp/vla_takeover_t-1"))
        with mock.patch.object(server, "_stop_payload") as stop:
            payload, code = server._terminate_payload("cancel during handoff")
        self.assertEqual(code, 200)
        stop.assert_not_called()
        self.assertIsNone(payload["safe_stop"])
        self.assertEqual(server._takeover["phase"], "idle")
        self.assertFalse(os.path.exists("/tmp/vla_takeover_t-1"))
        self.assertTrue(os.path.exists("/tmp/vla_stop_t-1"))

    def test_terminate_manual_run_skips_safestop(self):
        # manual 方案 run 终止同样不 SafeStop（厂商遥操会话在跑）。
        self._start_model_run(scheme="manual", run_mode="watcher")
        with mock.patch.object(server, "_stop_payload") as stop:
            payload, code = server._terminate_payload("finished")
        self.assertEqual(code, 200)
        stop.assert_not_called()
        self.assertIsNone(payload["safe_stop"])
        self.assertTrue(os.path.exists("/tmp/vla_stop_t-1"))

    def test_terminate_plain_model_run_keeps_safestop(self):
        self._start_model_run()
        with mock.patch.object(server, "_stop_payload", return_value={"stopped": True}) as stop:
            payload, code = server._terminate_payload("done")
        self.assertEqual(code, 200)
        stop.assert_called_once()
        self.assertEqual(payload["safe_stop"], {"stopped": True})
        try:
            os.remove("/tmp/vla_stop_t-1")
        except OSError:
            pass

    def test_snapshot_reports_takeover_only_while_busy(self):
        self._start_model_run()
        server._takeover_payload()
        # run 结束后（_active 清空前 _takeover 已由 finally 复位）快照不带接管态
        with server._state_lock:
            server._active["instruction"] = None
            server._takeover["task_id"] = None
            server._takeover["phase"] = "idle"
        snap = server._snapshot()
        self.assertIsNone(snap["takeover"])


class TakeoverButtonTests(unittest.TestCase):
    """右手柄 joy_button：仅按下沿触发，长按不连切，且复用页面状态机。"""

    def test_rising_edge_only_with_startup_baseline_and_debounce(self):
        edge = server._RisingEdgeButton(0.5)
        self.assertFalse(edge.update(False, now=0.0))  # 首帧只建基线
        self.assertTrue(edge.update(True, now=1.0))
        self.assertFalse(edge.update(True, now=1.2))   # 长按
        self.assertFalse(edge.update(False, now=1.3))
        self.assertFalse(edge.update(True, now=1.4))   # 防抖窗内
        self.assertFalse(edge.update(False, now=1.5))
        self.assertTrue(edge.update(True, now=1.6))

    def test_button_reuses_the_same_takeover_toggle(self):
        with mock.patch.object(
                server, "_takeover_payload",
                return_value=({"ok": True, "takeover": "requested"}, 200)) as toggle:
            server._takeover_button_toggle()
        # F5.2: 按压物理时刻（header.stamp 折算）随链路透传；无头戳 = None。
        toggle.assert_called_once_with(
            source="physical_button", pressed_at_unix_ms=None)
        with server._takeover_button_lock:
            self.assertEqual(
                server._takeover_button_status["last_result"], "requested")

    def test_button_passes_physical_press_stamp(self):
        pressed = 1788188900123
        with mock.patch.object(
                server, "_takeover_payload",
                return_value=({"ok": True, "takeover": "requested"}, 200)) as toggle:
            server._takeover_button_toggle(pressed_at_unix_ms=pressed)
        toggle.assert_called_once_with(
            source="physical_button", pressed_at_unix_ms=pressed)

    def test_msg_stamp_unix_ms_reads_header_stamp(self):
        from types import SimpleNamespace
        # 正常头戳：sec/nanosec → ms。
        msg = SimpleNamespace(header=SimpleNamespace(
            stamp=SimpleNamespace(sec=1788188900, nanosec=289_000_000)))
        self.assertEqual(server._msg_stamp_unix_ms(msg), 1788188900289)
        # 零戳（ROS「未设置」约定）与无 header/stamp → None，绝不当 1970。
        zero = SimpleNamespace(header=SimpleNamespace(
            stamp=SimpleNamespace(sec=0, nanosec=0)))
        self.assertIsNone(server._msg_stamp_unix_ms(zero))
        self.assertIsNone(server._msg_stamp_unix_ms(SimpleNamespace()))
        self.assertIsNone(server._msg_stamp_unix_ms(
            SimpleNamespace(header=SimpleNamespace())))


class TakeoverJudgeEquivalentTests(unittest.TestCase):
    """接管等效判定（系统设置 · 接管）：实体键接管成功 → 按等效目标同记人工判定。

    回归事故 run-6afee5c1a4bf：旧实现恒把接管同时记成 Watcher mistake，回看里
    「人工触发确认接管」的节点被读成「人工 mistake」。新语义：开关关（缺省）
    = 接管只是接管、不挂判定；开 = 按目标状态同记、底稿 source=takeover；目标
    未在本次圈选内同样不记（_watcher_state_enabled 运行态兜底）。"""

    def _snap(self, **over):
        snap = {
            "active_task_id": "run-t",
            "active_watcher_type": "human",
            "active_human_assist": False,
            "active_watcher_states": None,
            "active_execution_scheme": "model",
            "active_takeover_judge_equivalent": False,
            "active_takeover_judge_equivalent_state": "mistake",
        }
        snap.update(over)
        return snap

    def _toggle(self, snap):
        with mock.patch.object(
                server, "_takeover_payload",
                return_value=({"ok": True, "takeover": "requested"}, 200)), \
                mock.patch.object(server, "_snapshot", return_value=snap), \
                mock.patch.object(server, "_human_button_action") as action:
            server._takeover_button_toggle()
        return action

    def test_off_by_default_means_takeover_is_only_takeover(self):
        action = self._toggle(self._snap())
        action.assert_not_called()

    def test_on_records_mistake_equivalent_with_takeover_provenance(self):
        action = self._toggle(self._snap(
            active_takeover_judge_equivalent=True))
        action.assert_called_once_with(
            "mistake", pause=False, source="takeover")

    def test_on_records_selected_state(self):
        for state in ("complete", "error"):
            action = self._toggle(self._snap(
                active_takeover_judge_equivalent=True,
                active_takeover_judge_equivalent_state=state))
            action.assert_called_once_with(
                state, pause=False, source="takeover")

    def test_target_not_in_selection_records_nothing(self):
        # 本次圈选 complete/error，等效目标 mistake 未启用 → 运行态兜底不记账。
        action = self._toggle(self._snap(
            active_takeover_judge_equivalent=True,
            active_watcher_states=["complete", "error"]))
        action.assert_not_called()

    def test_no_override_surface_records_nothing(self):
        # 无判定头覆盖面（vlm 且未开人工辅助）：等效按键无落点，不记账。
        action = self._toggle(self._snap(
            active_takeover_judge_equivalent=True,
            active_watcher_type="vlm", active_human_assist=False))
        action.assert_not_called()

    def test_vlm_human_assist_surface_records(self):
        action = self._toggle(self._snap(
            active_takeover_judge_equivalent=True,
            active_watcher_type="vlm", active_human_assist=True))
        action.assert_called_once_with(
            "mistake", pause=False, source="takeover")


class TakeoverAuditTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.patch = mock.patch.object(server, "RUNS_ROOT", self.tmpdir.name)
        self.patch.start()

    def tearDown(self):
        server._takeover_trajectory_stop("audit-1", "test_cleanup")
        self.patch.stop()
        self.tmpdir.cleanup()

    def test_summary_preserves_multiple_sessions_and_trajectory(self):
        server._takeover_audit_event(
            "audit-1", "takeover_requested", session_id="s1", source="web")
        server._takeover_audit_event(
            "audit-1", "takeover_active", session_id="s1", source="web")
        trajectory = {"sample_count": 12, "left_path_m": 0.42}
        server._takeover_audit_event(
            "audit-1", "trajectory_summary", session_id="s1", source="web",
            trajectory=trajectory)
        server._takeover_audit_event(
            "audit-1", "takeover_resumed_model", session_id="s1",
            source="web", active_duration_ms=1234.5)
        server._takeover_audit_event(
            "audit-1", "takeover_requested", session_id="s2",
            source="physical_button")
        server._takeover_audit_event(
            "audit-1", "takeover_cancelled", session_id="s2",
            source="physical_button", active_duration_ms=None)

        summary = server._takeover_audit_summary("audit-1")
        self.assertEqual(summary["event_count"], 6)
        self.assertEqual(summary["session_count"], 2)
        self.assertEqual(summary["active_duration_ms"], 1234.5)
        self.assertEqual(summary["sessions"][0]["trajectory"], trajectory)
        self.assertEqual(
            summary["sessions"][1]["source"], "physical_button")


    def test_summary_prefers_explicit_clocks(self):
        # F5.2：受理钟（requested_at_unix_ms）/实体键戳（pressed_at_unix_ms）/
        # 遥操物理停止钟（teleop_stopped_at_unix_ms）优先于事件写盘 ts——
        # 落盘滞后（线程调度 + trajectory 收尾）不再混进会话区间。
        server._takeover_audit_event(
            "audit-2", "takeover_requested", session_id="s1", source="web",
            requested_at_unix_ms=1788188900950,
            pressed_at_unix_ms=1788188900900)
        resumed = server._takeover_audit_event(
            "audit-2", "takeover_resumed_model", session_id="s1",
            teleop_stopped_at_unix_ms=1788188904800)
        summary = server._takeover_audit_summary("audit-2")
        session = summary["sessions"][0]
        self.assertEqual(session["requested_at_unix_ms"], 1788188900950)
        self.assertEqual(session["pressed_at_unix_ms"], 1788188900900)
        self.assertEqual(session["ended_at_unix_ms"], 1788188904800)
        # 显式钟 ≠ 落盘 ts：终点吃的是物理停止钟，不是 trajectory 收尾后的
        # 事件写盘时刻。
        self.assertNotEqual(session["ended_at_unix_ms"],
                            resumed["timestamp_unix_ms"])
        self.assertIsNone(summary["sessions"][0].get("error"))

    def test_summary_legacy_events_fall_back_to_disk_ts(self):
        # 旧档（无显式钟字段）：requested/ended 退事件写盘 ts，pressed 恒 None
        # （键在，前端不做存在性分叉）。
        requested = server._takeover_audit_event(
            "audit-3", "takeover_requested", session_id="s1", source="web")
        ended = server._takeover_audit_event(
            "audit-3", "takeover_cancelled", session_id="s1", source="web")
        summary = server._takeover_audit_summary("audit-3")
        session = summary["sessions"][0]
        self.assertEqual(session["requested_at_unix_ms"],
                         requested["timestamp_unix_ms"])
        self.assertIsNone(session["pressed_at_unix_ms"])
        self.assertEqual(session["ended_at_unix_ms"],
                         ended["timestamp_unix_ms"])


class TakeoverReasonRecordTests(unittest.TestCase):
    """F5.3 接管理由落档：latest 保留旧形状 + takeover_reasons[] 追加式。"""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.patch = mock.patch.object(server, "RUNS_ROOT", self.tmpdir.name)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmpdir.cleanup()

    def test_reason_record_appends_history_and_keeps_latest(self):
        # 两条理由先后落档：latest=最新一条（旧形状覆盖式，零消费方破坏），
        # reasons[] 追加式保留全部历史——多会话接管/并行补录不再互相覆盖。
        server._takeover_reason_record("reason-1", {
            "audio": None, "text": "香蕉拿错了",
            "timestamp_unix_ms": 1788188900001, "client_unix_ms": None})
        server._takeover_reason_record("reason-1", {
            "audio": "takeover_reason_1788188905.wav", "text": None,
            "timestamp_unix_ms": 1788188905002, "client_unix_ms": 1788188904999})
        meta = json.loads(
            (Path(self.tmpdir.name) / "reason-1" / "run.json").read_text(
                encoding="utf-8"))
        self.assertEqual(meta["takeover_reason_latest"]["text"], None)
        self.assertEqual(meta["takeover_reason_latest"]["audio"],
                         "takeover_reason_1788188905.wav")
        self.assertEqual(
            [entry["text"] for entry in meta["takeover_reasons"]],
            ["香蕉拿错了", None])
        self.assertEqual(meta["takeover_reasons"][1]["client_unix_ms"],
                         1788188904999)

    def test_reason_record_preserves_preexisting_history(self):
        # 旧 run 已有 reasons 历史（前一次 F5 落档）：新条目追加在尾，不动历史。
        run_dir = Path(self.tmpdir.name) / "reason-2"
        run_dir.mkdir(parents=True)
        legacy = {"takeover_reason_latest": {"text": "旧理由",
                                             "timestamp_unix_ms": 1},
                  "takeover_reasons": [{"text": "旧理由", "timestamp_unix_ms": 1}]}
        (run_dir / "run.json").write_text(json.dumps(legacy), encoding="utf-8")
        server._takeover_reason_record("reason-2", {
            "audio": None, "text": "新理由",
            "timestamp_unix_ms": 2, "client_unix_ms": None})
        meta = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(
            [entry["text"] for entry in meta["takeover_reasons"]],
            ["旧理由", "新理由"])
        self.assertEqual(meta["takeover_reason_latest"]["text"], "新理由")


class AsrMarkerPayloadTests(unittest.TestCase):
    """F5.3 POST /asr/marker：录音窗口边界落 asr_markers.jsonl（server 墙钟主钟）。"""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.patch = mock.patch.object(server, "RUNS_ROOT", self.tmpdir.name)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmpdir.cleanup()

    def _rows(self, task_id):
        path = Path(self.tmpdir.name) / task_id / "asr_markers.jsonl"
        return [json.loads(line) for line in
                path.read_text(encoding="utf-8").splitlines() if line]

    def test_begin_writes_server_clock_row(self):
        # server 墙钟为主钟；client 戳只留档参考。
        payload, code = server._asr_marker_payload(
            {"phase": "begin", "task_id": "asr-1",
             "client_unix_ms": 1788188900123}, {})
        self.assertEqual(code, 200)
        self.assertEqual(payload["ok"], True)
        self.assertEqual(payload["task_id"], "asr-1")
        rows = self._rows("asr-1")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["phase"], "begin")
        self.assertEqual(rows[0]["task_id"], "asr-1")
        self.assertEqual(rows[0]["client_unix_ms"], 1788188900123)
        self.assertGreater(rows[0]["timestamp_unix_ms"], 0)

    def test_rejects_bad_phase(self):
        payload, code = server._asr_marker_payload(
            {"phase": "midway", "task_id": "asr-1"}, {})
        self.assertEqual(code, 400)
        self.assertIn("phase", payload["error"])

    def test_task_id_falls_back_to_active_run(self):
        # 无 body task_id / 无 X-Task-Id 头 → 当前活动 run；连活动 run 都没有
        # 才 400（无法定位归属的 marker 是悬空数据，宁拒不落）。
        with mock.patch.object(server, "_active",
                               {"task_id": "active-run"}):
            payload, code = server._asr_marker_payload({"phase": "end"}, {})
            self.assertEqual(code, 200)
            self.assertEqual(payload["task_id"], "active-run")
            self.assertEqual(self._rows("active-run")[-1]["phase"], "end")
        with mock.patch.object(server, "_active", {}):
            payload, code = server._asr_marker_payload({"phase": "end"}, {})
            self.assertEqual(code, 400)

    def test_header_task_id_beats_active_run(self):
        # 显式 X-Task-Id 头优先于活动 run 兜底（补录可能针对已结束的任务）。
        with mock.patch.object(server, "_active", {"task_id": "active-run"}):
            payload, code = server._asr_marker_payload(
                {"phase": "begin"}, {"X-Task-Id": "asr-2"})
            self.assertEqual(code, 200)
            self.assertEqual(payload["task_id"], "asr-2")
            self.assertEqual(self._rows("asr-2")[-1]["task_id"], "asr-2")


def _pcm_wav(seconds=0.5, rate=16000, amplitude=8000, channels=1):
    """16bit PCM WAV 字节（交替 ±amplitude → 整段 RMS == amplitude）。"""
    frames = int(seconds * rate)
    data = bytearray()
    value = int(amplitude)
    for i in range(frames * channels):
        data += (value if i % 2 == 0 else -value).to_bytes(2, "little", signed=True)
    body = bytes(data)
    return (b"RIFF" + (36 + len(body)).to_bytes(4, "little") + b"WAVE"
            + b"fmt " + (16).to_bytes(4, "little")
            + (1).to_bytes(2, "little") + channels.to_bytes(2, "little")
            + rate.to_bytes(4, "little") + (rate * channels * 2).to_bytes(4, "little")
            + (channels * 2).to_bytes(2, "little") + (16).to_bytes(2, "little")
            + b"data" + len(body).to_bytes(4, "little") + body)


class AsrAudioRetainTests(unittest.TestCase):
    """POST /asr 原声留存：_asr_audio_retain 落 <run>/audio/（识别成败/服务
    配置无关——音频即数据）；asr_used 台账行随带 audio_file/retained。

    F13：近乎无声的不落盘；同一次说话被录两遍（双标签页/双开麦）只留一份。"""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.patch = mock.patch.object(server, "RUNS_ROOT", self.tmpdir.name)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmpdir.cleanup()

    def test_wav_written_and_rel_name_returned(self):
        name = server._asr_audio_retain(
            "run-a", b"RIFF....WAVE", "audio/wav", 1234567890123)
        self.assertEqual(name, "audio/asr_1234567890123.wav")
        target = (Path(self.tmpdir.name) / "run-a" / "audio"
                  / "asr_1234567890123.wav")
        self.assertEqual(target.read_bytes(), b"RIFF....WAVE")

    def test_webm_ext_for_non_wav_content(self):
        name = server._asr_audio_retain(
            "run-a", b"\x1a\x45\xdf\xa3", "video/webm", 1234567890456)
        self.assertEqual(name, "audio/asr_1234567890456.webm")
        self.assertTrue((Path(self.tmpdir.name) / "run-a" / "audio"
                         / "asr_1234567890456.webm").exists())

    def test_degenerate_inputs_retain_nothing(self):
        # 空体 / 无任务 / 非法 task / 超识别上限：一律 None 不落盘（与 413
        # 同尺——超限的体量不悄悄留存）。
        self.assertIsNone(server._asr_audio_retain("run-a", b"", "audio/wav", 1))
        self.assertIsNone(server._asr_audio_retain("", b"x", "audio/wav", 1))
        self.assertIsNone(
            server._asr_audio_retain("bad..id", b"x", "audio/wav", 1))
        self.assertIsNone(server._asr_audio_retain(
            "run-a", b"x" * (server.ASR_MAX_BYTES + 1), "audio/wav", 1))
        self.assertFalse((Path(self.tmpdir.name) / "run-a").exists())

    def test_silent_wav_not_retained(self):
        # 开麦首段近乎无声（RMS ~466/660 实测）：留着只会让回放多一段听不出
        # 内容的录音——不落盘，但台账记 level/silent 供排障。
        info = server._asr_audio_retain_info(
            "run-a", _pcm_wav(amplitude=200), "audio/wav", 1_700_000_000_000)
        self.assertIsNone(info["file"])
        self.assertTrue(info["silent"])
        self.assertLess(info["level"], 800)
        self.assertFalse((Path(self.tmpdir.name) / "run-a" / "audio").exists())

    def test_overlapping_capture_kept_once(self):
        # 同一段说话录了第二遍（采集窗重叠 4/5）：复用第一份，不再落第二个文件。
        first = server._asr_audio_retain_info(
            "run-a", _pcm_wav(seconds=5, amplitude=6000), "audio/wav",
            1_700_000_000_000)
        self.assertEqual(first["file"], "audio/asr_1700000000000.wav")
        second = server._asr_audio_retain_info(
            "run-a", _pcm_wav(seconds=5, amplitude=6000), "audio/wav",
            1_700_000_001_000)
        self.assertEqual(second["file"], first["file"])
        self.assertEqual(second["deduped"], "asr_1700000000000.wav")
        self.assertEqual(
            len(list((Path(self.tmpdir.name) / "run-a" / "audio").iterdir())), 1)

    def test_non_overlapping_capture_is_a_new_file(self):
        server._asr_audio_retain_info(
            "run-a", _pcm_wav(seconds=2, amplitude=6000), "audio/wav",
            1_700_000_000_000)
        later = server._asr_audio_retain_info(
            "run-a", _pcm_wav(seconds=2, amplitude=6000), "audio/wav",
            1_700_000_100_000)
        self.assertEqual(later["file"], "audio/asr_1700000100000.wav")
        self.assertIsNone(later["deduped"])

    def test_unparseable_wav_keeps_legacy_behaviour(self):
        # 认不出格式的字节照旧原样留存（不猜时长/RMS，静音与重复判定不生效）。
        info = server._asr_audio_retain_info(
            "run-a", b"RIFF....WAVE", "audio/wav", 1_700_000_000_000)
        self.assertEqual(info["file"], "audio/asr_1700000000000.wav")
        self.assertIsNone(info["level"])
        self.assertFalse(info["silent"])

    def test_asr_used_write_carries_audio_file_and_retained(self):
        server._asr_used_write(
            "run-a", path="/asr", audio_bytes=2048,
            payload={"ok": True, "retained": True}, code=200,
            received_ms=1000, returned_ms=1300,
            audio_file="audio/asr_1000.wav", retained=True)
        rows = [json.loads(line) for line in
                (Path(self.tmpdir.name) / "run-a"
                 / "asr_used.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["audio_file"], "audio/asr_1000.wav")
        self.assertTrue(rows[0]["retained"])
        # 旧形状键照旧（audio_bytes/text/duration_ms 兼容契约）。
        self.assertEqual(rows[0]["audio_bytes"], 2048)
        self.assertEqual(rows[0]["duration_ms"], 300)
        # F13 增补键：近乎无声/重复留存的痕迹（旧档无此键 → None/False 同退）。
        self.assertIsNone(rows[0]["level"])
        self.assertFalse(rows[0]["silent"])
        self.assertIsNone(rows[0]["deduped"])
        self.assertIsNone(rows[0]["text"])


class QuickTakeoverTriggerTests(unittest.TestCase):
    """旧双扳机快速入口（_DualTriggerGate/_quick_takeover_trigger）已整链移除
    （2026-08 死链清理）；本类仅保留 enter_only 接管语义的回归用例。"""

    def setUp(self):
        self._active_saved = dict(server._active)
        self._takeover_saved = dict(server._takeover)

    def tearDown(self):
        server._active.clear()
        server._active.update(self._active_saved)
        server._takeover.clear()
        server._takeover.update(self._takeover_saved)

    def test_enter_only_never_cancels_requested_or_active(self):
        with server._state_lock:
            server._active["task_id"] = "t-quick"
            server._active["instruction"] = "pick"
            server._active["execution_scheme"] = "model"
            server._takeover["task_id"] = "t-quick"
            server._takeover["phase"] = "active"
            server._takeover["error"] = None
        with mock.patch.object(server, "_teleop_stop") as stop:
            payload, code = server._takeover_payload(enter_only=True)
        self.assertEqual(code, 200)
        self.assertTrue(payload["unchanged"])
        self.assertEqual(payload["takeover"], "active")
        stop.assert_not_called()


class HomeOnStopTests(unittest.TestCase):
    """结束连带操作（home_on_stop）：run 以任何路径结束（有无遥操会话）都自动
    触发自研归零（ReturnHome，后台线程）。例外：遥操 STOP 未落成（会话仍 active，
    机械臂所有权未交回）跳过归零；home_on_stop=false 不归零。"""

    def setUp(self):
        self._teleop_saved = dict(server._teleop_state)

    def tearDown(self):
        server._teleop_state.clear()
        server._teleop_state.update(self._teleop_saved)

    def test_teleop_stop_returns_true_only_when_releasing(self):
        with mock.patch.object(server, "_rap_teleop", mock.Mock()) as tele:
            # 无会话 → False（纯模型 run 的收尾没有遥操要停，归零另判）
            self.assertFalse(server._teleop_stop("end", task_id="t-1"))
            # owner 不匹配 → False（别人的遥操别人收）
            with server._state_lock:
                server._teleop_state["active"] = True
                server._teleop_state["task_id"] = "other"
            self.assertFalse(server._teleop_stop("end", task_id="t-1"))
            # 自己的会话 → True 并真发 STOP
            with server._state_lock:
                server._teleop_state["active"] = True
                server._teleop_state["task_id"] = "t-1"
            self.assertTrue(server._teleop_stop("end", task_id="t-1"))
        tele.stop.assert_called_once_with()

    def test_teleop_stop_failure_preserves_owner_for_retry(self):
        with server._state_lock:
            server._teleop_state["active"] = True
            server._teleop_state["task_id"] = "t-1"
            server._teleop_state["started_at"] = 123.0
        with mock.patch.object(
                server, "_rap_teleop",
                mock.Mock(stop=mock.Mock(side_effect=RuntimeError("RAP busy")))):
            self.assertFalse(server._teleop_stop("cancel", task_id="t-1"))
        self.assertTrue(server._teleop_state["active"])
        self.assertEqual(server._teleop_state["task_id"], "t-1")
        self.assertEqual(server._teleop_state["started_at"], 123.0)

    def test_auto_home_after_run_triggers_internal_return_home(self):
        with mock.patch.object(server, "_auto_home_internal") as home:
            server._auto_home_after_run("t-9")
        home.assert_called_once_with("t-9")

    def test_run_end_home_fires_for_plain_model_run(self):
        with server._state_lock:
            server._teleop_state["active"] = False
            server._teleop_state["task_id"] = None
        with mock.patch.object(server, "_auto_home_internal") as home:
            server._auto_home_on_run_end("t-run", True)
        home.assert_called_once_with("t-run")

    def test_run_end_home_skipped_when_teleop_stop_failed(self):
        with server._state_lock:
            server._teleop_state["active"] = True
            server._teleop_state["task_id"] = "t-run"
        with mock.patch.object(server, "_auto_home_internal") as home:
            server._auto_home_on_run_end("t-run", True)
        home.assert_not_called()

    def test_run_end_home_skipped_when_disabled(self):
        with server._state_lock:
            server._teleop_state["active"] = False
            server._teleop_state["task_id"] = None
        with mock.patch.object(server, "_auto_home_internal") as home:
            server._auto_home_on_run_end("t-run", False)
        home.assert_not_called()


class TakeoverReasonGateTests(unittest.TestCase):
    """接管理由门控——「接管理由必填」是交权扣门的唯一驱动：

    - 「接管理由必须填写」开（takeover_reason_required=true）：受理接管 =
      扣门 awaiting_reason——接管哨兵照落（机械臂立即原地悬停）、相位照常
      requested，但 run 线程不得拉起遥操；只有带非空文本的
      /takeover/reason 才解除扣门（gate_released）。modal/parallel 不再分叉：
      parallel_reason 只决定「回放调整期并行补录面板」的入口，不构成任何门。
    - 扣门中无文本又无录音的提交 = 400，扣门不动。
    - 理由不强制（缺省）：不扣门、弹窗根本不触发，点接管立即交权
      （awaiting_reason=false，理由按空存档）。
    - 弹窗「取消接管」= 显式 action=cancel：requested 与 replay 预览阶段
      都能可靠撤销并恢复模型驱动。
    """

    def setUp(self):
        self._active_saved = dict(server._active)
        self._takeover_saved = dict(server._takeover)
        self._runs_tmp = tempfile.TemporaryDirectory()
        self._runs_patch = mock.patch.object(
            server, "RUNS_ROOT", self._runs_tmp.name)
        self._runs_patch.start()

    def tearDown(self):
        server._takeover_trajectory_stop("t-1", "test_cleanup")
        self._runs_patch.stop()
        self._runs_tmp.cleanup()
        server._active.clear()
        server._active.update(self._active_saved)
        server._takeover.clear()
        server._takeover.update(self._takeover_saved)
        for path in ("/tmp/vla_takeover_t-1", "/tmp/vla_takeover_hold_t-1",
                     "/tmp/vla_takeover_pause_owner_t-1", "/tmp/vla_pause_t-1"):
            try:
                os.remove(path)
            except OSError:
                pass

    def _start_model_run(self, parallel=True, required=False):
        with server._state_lock:
            server._active["instruction"] = "pick the cube"
            server._active["task_id"] = "t-1"
            server._active["run_mode"] = "joint"
            server._active["execution_scheme"] = "model"
            server._active["takeover_parallel_reason"] = parallel
            server._active["takeover_reason_required"] = required
            server._takeover["task_id"] = None
            server._takeover["phase"] = "idle"
            server._takeover["reason_mode"] = None
            server._takeover["awaiting_reason"] = False
            server._takeover["reason"] = None

    def _reason(self, audio: bytes = b"", text: str = ""):
        headers = {"X-Task-Id": "t-1"}
        if text:
            headers["X-Asr-Text"] = text
        return server._takeover_reason_payload(audio, headers)

    def test_parallel_entry_no_gate(self):
        self._start_model_run(parallel=True)
        payload, code = server._takeover_payload()
        self.assertEqual(code, 200)
        self.assertEqual(payload["takeover"], "requested")
        self.assertFalse(payload["awaiting_reason"])
        self.assertFalse(server._takeover["awaiting_reason"])
        self.assertEqual(server._takeover["reason_mode"], "parallel")
        self.assertFalse(server._snapshot()["takeover"]["awaiting_reason"])

    def test_parallel_entry_gates_when_required(self):
        # 新语义：必要 = 弹窗扣门，不区分 modal/parallel——parallel_reason 只剩
        # 「回放调整期并行补录面板」入口语义，不构成任何门控豁免。
        self._start_model_run(parallel=True, required=True)
        payload, code = server._takeover_payload()
        self.assertEqual(code, 200)
        self.assertTrue(payload["awaiting_reason"])
        self.assertTrue(server._takeover["awaiting_reason"])
        self.assertEqual(server._takeover["reason_mode"], "parallel")
        # 非空理由照常解扣门（与 modal 路径同一份 /takeover/reason 处理）。
        payload, code = self._reason(text="模型跑偏了")
        self.assertEqual(code, 200, payload)
        self.assertTrue(payload["gate_released"])
        self.assertFalse(server._takeover["awaiting_reason"])

    def test_modal_entry_gates_handoff(self):
        self._start_model_run(parallel=False, required=True)
        payload, code = server._takeover_payload()
        self.assertEqual(code, 200)
        self.assertTrue(payload["awaiting_reason"])
        # 哨兵照落——机械臂立即原地悬停；相位 requested，但扣门已扣上。
        self.assertTrue(os.path.exists("/tmp/vla_takeover_t-1"))
        self.assertTrue(server._takeover["awaiting_reason"])
        self.assertEqual(server._takeover["reason_mode"], "modal")
        self.assertEqual(server._takeover["phase"], "requested")
        self.assertTrue(server._snapshot()["takeover"]["awaiting_reason"])

    def test_modal_reason_text_releases_gate(self):
        self._start_model_run(parallel=False, required=True)
        server._takeover_payload()
        payload, code = self._reason(text="模型把苹果抓进错盘子")
        self.assertEqual(code, 200, payload)
        self.assertTrue(payload["gate_released"])
        self.assertIsNone(payload["audio"], "纯文本提交不落地录音文件")
        self.assertFalse(server._takeover["awaiting_reason"])
        self.assertEqual(server._takeover["reason"], "模型把苹果抓进错盘子")

    def test_modal_reason_percent_encoded_header_decodes(self):
        # 前端 fetch 头值只许 ISO-8859-1：中文理由 encodeURIComponent 后上送，
        # 服务端必须 unquote 还原（否则 fetch 在浏览器侧构造请求时就抛错）。
        from urllib.parse import quote
        self._start_model_run(parallel=False, required=True)
        server._takeover_payload()
        payload, code = self._reason(text=quote("随便试试", safe=""))
        self.assertEqual(code, 200, payload)
        self.assertTrue(payload["gate_released"])
        self.assertEqual(payload["text"], "随便试试")
        self.assertEqual(server._takeover["reason"], "随便试试")

    def test_modal_entry_no_gate_when_not_required(self):
        # 缺省（系统设置「接管理由必须填写」关）：modal 也不扣门、不弹窗——
        # 点接管立即交权，理由记空（体感同 parallel 静默版）。
        self._start_model_run(parallel=False)
        payload, code = server._takeover_payload()
        self.assertEqual(code, 200, payload)
        self.assertFalse(payload["awaiting_reason"],
                         "理由不强制：modal 受理接管不得扣门")
        self.assertFalse(server._takeover["awaiting_reason"])
        self.assertEqual(server._takeover["reason_mode"], "modal")

    def test_modal_empty_reason_keeps_gate(self):
        # 「接管理由必须填写」开：空理由/无文本录音都不解扣门。
        self._start_model_run(parallel=False, required=True)
        server._takeover_payload()
        payload, code = self._reason()
        self.assertEqual(code, 400)
        self.assertTrue(server._takeover["awaiting_reason"])
        # 只有录音没有文本同样不解锁——理由必填。
        payload, code = self._reason(audio=b"RIFF....WAVE")
        self.assertEqual(code, 400)
        self.assertIn("非空文本", payload["error"])
        self.assertTrue(server._takeover["awaiting_reason"])

    def test_modal_audio_only_rejected_before_side_effects(self):
        # 「必填扣门内仅有录音」入口即拒：音频与理由台账一条都不落（修掉
        # 旧实现「台账/录音先落档、然后才 400」的半提交）。
        self._start_model_run(parallel=False, required=True)
        server._takeover_payload()
        run_dir = Path(self._runs_tmp.name) / "t-1"
        self._reason(audio=b"RIFF....WAVE")
        self.assertFalse(list(run_dir.glob("takeover_reason_*")))
        meta_path = run_dir / "run.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8")) \
            if meta_path.exists() else {}
        self.assertNotIn("takeover_reasons", meta)
        self.assertTrue(server._takeover["awaiting_reason"])

    def test_modal_audio_with_text_releases_and_records(self):
        self._start_model_run(parallel=False, required=True)
        server._takeover_payload()
        payload, code = self._reason(audio=b"RIFF....WAVE", text="错了")
        self.assertEqual(code, 200, payload)
        self.assertTrue(payload["gate_released"])
        self.assertTrue(payload["audio"].startswith("takeover_reason_"))

    def test_text_only_reason_links_latest_retained_audio(self):
        # 客户端只发文本时真录音在 /asr 留存里：把最近一段还没归属的那份挂到这条
        # 理由上——回放详情能直接播，文本与音频也不再靠「按顺序猜」。
        self._start_model_run(parallel=True)
        run_dir = Path(self._runs_tmp.name) / "t-1"
        audio_dir = run_dir / "audio"
        audio_dir.mkdir(parents=True, exist_ok=True)
        stamp = int(time.time() * 1000) - 5_000
        (audio_dir / f"asr_{stamp}.wav").write_bytes(_pcm_wav(seconds=1))
        payload, code = self._reason(text="稍微夹到盘子了")
        self.assertEqual(code, 200, payload)
        self.assertEqual(payload["audio"], f"asr_{stamp}.wav")
        meta = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["takeover_reasons"][-1]["audio"], f"asr_{stamp}.wav")
        self.assertFalse(list(run_dir.glob("takeover_reason_*")))

    def test_empty_or_json_reason_body_is_not_saved_as_audio(self):
        # 历史版本只发文本时 body 是 {}（2 字节）：不再落一个假的 webm 音频文件
        # （回放详情里那个播放器永远是死的——现场反馈的来源）。
        self._start_model_run(parallel=True)
        payload, code = self._reason(audio=b"{}", text="旧客户端的空壳")
        self.assertEqual(code, 200, payload)
        self.assertIsNone(payload["audio"])
        self.assertFalse(
            list((Path(self._runs_tmp.name) / "t-1").glob("takeover_reason_*")))

    def test_linked_audio_is_not_reused_by_a_second_reason(self):
        self._start_model_run(parallel=True)
        run_dir = Path(self._runs_tmp.name) / "t-1"
        audio_dir = run_dir / "audio"
        audio_dir.mkdir(parents=True, exist_ok=True)
        stamp = int(time.time() * 1000) - 5_000
        (audio_dir / f"asr_{stamp}.wav").write_bytes(_pcm_wav(seconds=1))
        first, _ = self._reason(text="第一条")
        second, _ = self._reason(text="第二条")
        self.assertEqual(first["audio"], f"asr_{stamp}.wav")
        self.assertIsNone(second["audio"])

    def test_unknown_action_rejected(self):
        self._start_model_run()
        payload, code = server._takeover_payload(action="bogus")
        self.assertEqual(code, 400)

    def test_explicit_cancel_during_requested_restores_model(self):
        self._start_model_run(parallel=False, required=True)
        server._takeover_payload()
        self.assertTrue(server._takeover["awaiting_reason"])
        payload, code = server._takeover_payload(action="cancel")
        self.assertEqual(code, 200, payload)
        self.assertEqual(payload["takeover"], "cancelled")
        self.assertFalse(server._takeover["awaiting_reason"])
        self.assertEqual(server._takeover["phase"], "idle")
        self.assertFalse(os.path.exists("/tmp/vla_takeover_t-1"))
        self.assertFalse(os.path.exists("/tmp/vla_pause_t-1"))

    def test_explicit_cancel_during_replay_stops_session(self):
        # replay 预览阶段：toggle 的第二按是「确认」，弹窗的「取消接管」必须
        # 另有显式通道——回放会话（运动锁持有者）与跟随都收掉才安全放行。
        self._start_model_run(parallel=False)
        with server._state_lock:
            server._takeover["task_id"] = "t-1"
            server._takeover["phase"] = "replay"
            server._takeover["session_id"] = "takeover-x"
            server._takeover["requested_at"] = 100.0
            server._takeover["awaiting_reason"] = True
            server._takeover["replay_control_active"] = False
        Path("/tmp/vla_takeover_t-1").touch()
        with mock.patch.object(server, "_platform_replay_control_stop", return_value={"ok": True, "active": False}) as rstop, \
                mock.patch.object(server, "_platform_replay_follow", return_value={"ok": True}) as rfollow:
            payload, code = server._takeover_payload(action="cancel")
        self.assertEqual(code, 200, payload)
        self.assertEqual(payload["takeover"], "cancelled")
        rstop.assert_called_once()
        rfollow.assert_called_once_with(False)
        self.assertEqual(server._takeover["phase"], "idle")
        self.assertFalse(server._takeover["awaiting_reason"])
        self.assertFalse(os.path.exists("/tmp/vla_takeover_t-1"))


class TakeoverReplayCleanupTests(TakeoverEndpointTests):
    """Run-close/terminate replay cleanup must not unlock into unsafe motion."""

    def _replay_state(self):
        self._start_model_run()
        with server._state_lock:
            server._takeover.update({
                "task_id": "t-1",
                "phase": "replay",
                "session_id": "takeover-x",
                "requested_at": 100.0,
                "replay_control_active": True,
            })

    def test_reset_unconfirmed_stop_raises_and_does_not_toggle_follow(self):
        self._replay_state()
        with mock.patch.object(server, "_platform_replay_control_stop",
                               return_value={"ok": False, "active": True}) as stop, \
                mock.patch.object(server, "_platform_replay_follow") as follow, \
                mock.patch.object(server, "_takeover_trajectory_stop"), \
                mock.patch.object(server, "_takeover_resume_after_handoff"):
            with self.assertRaises(RuntimeError):
                server._takeover_reset("t-1")
        stop.assert_called_once()
        follow.assert_not_called()
        self.assertEqual(server._takeover["phase"], "replay")
        self.assertTrue(server._takeover["replay_control_active"])

    def test_reset_throws_keeps_replay_authority(self):
        self._replay_state()
        with mock.patch.object(server, "_platform_replay_control_stop",
                               side_effect=RuntimeError("still stopping")) as stop, \
                mock.patch.object(server, "_platform_replay_follow") as follow, \
                mock.patch.object(server, "_takeover_trajectory_stop"), \
                mock.patch.object(server, "_takeover_resume_after_handoff"):
            with self.assertRaises(RuntimeError):
                server._takeover_reset("t-1")
        stop.assert_called_once()
        follow.assert_not_called()
        self.assertEqual(server._takeover["phase"], "replay")
        self.assertTrue(server._takeover["replay_control_active"])

    def test_later_confirmed_recovery_stops_replay_and_follow(self):
        self._replay_state()
        with mock.patch.object(server, "_platform_replay_control_stop",
                               return_value={"ok": True, "active": False}) as stop, \
                mock.patch.object(server, "_platform_replay_follow",
                                  return_value={"ok": True}) as follow, \
                mock.patch.object(server, "_takeover_trajectory_stop"), \
                mock.patch.object(server, "_takeover_resume_after_handoff"):
            server._takeover_reset("t-1")
        stop.assert_called_once()
        follow.assert_called_once_with(False)
        self.assertEqual(server._takeover["phase"], "idle")
        self.assertFalse(server._takeover["replay_control_active"])

    def test_terminate_unconfirmed_returns_pending_and_does_not_follow(self):
        self._replay_state()
        with mock.patch.object(server, "_platform_replay_control_stop",
                               return_value={"ok": False, "active": True}) as stop, \
                mock.patch.object(server, "_platform_replay_follow") as follow, \
                mock.patch.object(server, "_takeover_trajectory_stop"), \
                mock.patch.object(server, "_takeover_resume_after_handoff"), \
                mock.patch.object(server, "_takeover_audit_event"), \
                mock.patch.object(server, "_emit_system_event"):
            payload, code = server._terminate_payload("test replay stop")
        self.assertEqual(code, 200, payload)
        self.assertTrue(payload["takeover_cleanup_pending"])
        self.assertIn("回放尚未停止", payload["takeover_cleanup_error"])
        stop.assert_called()
        follow.assert_not_called()
        self.assertEqual(server._takeover["phase"], "replay")
        self.assertTrue(server._takeover["replay_control_active"])

    def test_terminate_confirmed_stops_replay_and_follow_once(self):
        self._replay_state()
        with mock.patch.object(server, "_platform_replay_control_stop",
                               return_value={"ok": True, "active": False}) as stop, \
                mock.patch.object(server, "_platform_replay_follow",
                                  return_value={"ok": True}) as follow, \
                mock.patch.object(server, "_takeover_trajectory_stop"), \
                mock.patch.object(server, "_takeover_resume_after_handoff"), \
                mock.patch.object(server, "_takeover_audit_event"), \
                mock.patch.object(server, "_emit_system_event"):
            payload, code = server._terminate_payload("test replay stop")
        self.assertEqual(code, 200, payload)
        self.assertFalse(payload.get("takeover_cleanup_pending", False))
        stop.assert_called_once()
        follow.assert_called_once_with(False)
        self.assertEqual(server._takeover["phase"], "idle")
        self.assertFalse(server._takeover["replay_control_active"])


class StartTeleopGateBypassTests(unittest.TestCase):
    """以遥操启动（source=start_teleop）的门控豁免（2026-09-16 定调）：

    发车瞬间模型还没录下任何轨迹，没有可回放的东西，也不存在「为什么
    接管」——「接管前轨迹回放」与「接管理由必填」两门对发车自动接管
    一律豁免：相位直落 requested、不扣 awaiting_reason；两门配置真值
    仍照记审计。之后运行中操作员按「接管」走完整配置流程（回放调整 /
    理由必填照常）。发车接管被拒/失败后操作员手动按下接管，同样按
    普通接管流程对待（那个时候模型已录下轨迹，回放有意义）。"""

    def setUp(self):
        self._active_saved = dict(server._active)
        self._takeover_saved = dict(server._takeover)
        self._runs_tmp = tempfile.TemporaryDirectory()
        self._runs_patch = mock.patch.object(
            server, "RUNS_ROOT", self._runs_tmp.name)
        self._runs_patch.start()

    def tearDown(self):
        server._takeover_trajectory_stop("t-1", "test_cleanup")
        self._runs_patch.stop()
        self._runs_tmp.cleanup()
        server._active.clear()
        server._active.update(self._active_saved)
        server._takeover.clear()
        server._takeover.update(self._takeover_saved)
        for path in ("/tmp/vla_takeover_t-1", "/tmp/vla_takeover_hold_t-1",
                     "/tmp/vla_takeover_pause_owner_t-1", "/tmp/vla_pause_t-1"):
            try:
                os.remove(path)
            except OSError:
                pass

    def _start_model_run(self, *, replay=False, required=False):
        with server._state_lock:
            server._active["instruction"] = "pick the cube"
            server._active["task_id"] = "t-1"
            server._active["run_mode"] = "joint"
            server._active["execution_scheme"] = "model"
            server._active["takeover_parallel_reason"] = True
            server._active["takeover_replay"] = replay
            server._active["takeover_reason_required"] = required
            server._takeover["task_id"] = None
            server._takeover["phase"] = "idle"
            server._takeover["error"] = None
            server._takeover["source"] = None
            server._takeover["session_id"] = None
            server._takeover["requested_at"] = None
            server._takeover["active_at"] = None
            server._takeover["awaiting_reason"] = False
            server._takeover["reason"] = None

    def _events(self):
        return [json.loads(line) for line in Path(
            self._runs_tmp.name, "t-1", "takeover.jsonl"
        ).read_text(encoding="utf-8").splitlines()]

    def test_start_teleop_skips_replay_phase(self):
        # 「接管回放」开着：发车即接管不进 replay 相位、不起回放机器
        # （hold 等待 / 主从跟随 / 连续回放控制一个都不碰）。
        self._start_model_run(replay=True)
        with mock.patch.object(server, "_platform_replay_follow") as follow, \
                mock.patch.object(server, "_takeover_wait_for_motion_hold") as hold, \
                mock.patch.object(server, "_platform_replay_control_start") as ctrl:
            payload, code = server._takeover_payload(source="start_teleop")
        self.assertEqual(code, 200, payload)
        self.assertEqual(payload["takeover"], "requested")
        self.assertEqual(server._takeover["phase"], "requested")
        self.assertFalse(server._takeover["replay_enabled"])
        follow.assert_not_called()
        hold.assert_not_called()
        ctrl.assert_not_called()
        self.assertTrue(os.path.exists("/tmp/vla_takeover_t-1"))
        # 审计直落 takeover_requested，source 可查是发车碰开的
        events = self._events()
        self.assertEqual(events[-1]["event"], "takeover_requested")
        self.assertEqual(events[-1]["source"], "start_teleop")

    def test_start_teleop_skips_reason_gate_but_audits_config(self):
        # 「接管理由必填」开着：发车接管不扣门（awaiting_reason=False），
        # 但审计仍记配置真值 reason_required=True + reason=""（空理由生效）。
        self._start_model_run(required=True)
        payload, code = server._takeover_payload(source="start_teleop")
        self.assertEqual(code, 200, payload)
        self.assertEqual(payload["takeover"], "requested")
        self.assertFalse(payload["awaiting_reason"])
        self.assertFalse(server._takeover["awaiting_reason"])
        self.assertEqual(server._takeover["reason_mode"], "parallel")
        self.assertTrue(os.path.exists("/tmp/vla_takeover_t-1"))
        events = self._events()
        self.assertTrue(events[-1]["reason_required"])
        self.assertFalse(events[-1]["awaiting_reason"])
        self.assertEqual(events[-1]["reason"], "")

    def test_later_web_takeover_follows_configured_flow(self):
        # 后续运行中按「接管」：回放与理由必填两门照常——配置没有被发车
        # 豁免冲掉。先受理一次发车接管（豁免），取消，再以 web 来源接管。
        self._start_model_run(replay=True, required=True)
        payload, code = server._takeover_payload(source="start_teleop")
        self.assertEqual(code, 200, payload)
        payload, code = server._takeover_payload(action="cancel")
        self.assertEqual(code, 200, payload)
        self.assertEqual(server._takeover["phase"], "idle")

        replay_control_status = {
            "ok": True, "active": True, "cursor_index": 4.0, "cursor_total": 5,
            "cursor_fraction": 1.0, "axis": 0.0, "direction": "hold",
            "speed": 0.0, "at_earliest": False, "at_latest": True,
            "trajectory_point_count": 5, "trajectory_generation": 1, "error": "",
        }
        with mock.patch.object(server, "_platform_replay_follow",
                               return_value={"ok": True}) as follow, \
                mock.patch.object(server, "_takeover_wait_for_motion_hold",
                                  return_value=True), \
                mock.patch.object(server, "_platform_replay_control_start",
                                  return_value=replay_control_status):
            payload, code = server._takeover_payload(source="web")
        self.assertEqual(code, 200, payload)
        self.assertEqual(payload["takeover"], "replay")
        self.assertEqual(server._takeover["phase"], "replay")
        self.assertTrue(server._takeover["awaiting_reason"])
        follow.assert_called_once_with(True)
        # 收尾：取消回放接管（连带 reset 停掉 axis sender），不给后续用例留现场
        with mock.patch.object(server, "_platform_replay_control_stop",
                               return_value={**replay_control_status,
                                             "active": False}), \
                mock.patch.object(server, "_platform_replay_follow",
                                  return_value={"ok": True}):
            payload, code = server._takeover_payload(action="cancel")
        self.assertEqual(code, 200, payload)
        self.assertEqual(server._takeover["phase"], "idle")


class TakeoverDialogSyncTests(unittest.TestCase):
    """modal 接管理由弹窗 = mistake 同构的实体键交互：kind=takeover 合法、
    全程不碰 dialog pause owner（悬停归接管 sentinel 管，关弹窗也不许误删
    接管悬停）；实体 SW2/SW1 边沿照旧转成一次性 confirm/cancel 事件。"""

    def setUp(self):
        with server._human_dialog_lock:
            self._dialog_saved = dict(server._human_dialog)
        self.addCleanup(self._restore_dialog)

    def _restore_dialog(self):
        with server._human_dialog_lock:
            server._human_dialog.clear()
            server._human_dialog.update(self._dialog_saved)

    def _live_snap(self):
        return {"busy": True, "active_task_id": "t-1"}

    def test_unknown_kind_rejected(self):
        payload, code = server._human_dialog_payload(True, "bogus", "t-1")
        self.assertEqual(code, 400, payload)

    def test_takeover_kind_accepted_without_pause_owner(self):
        with mock.patch.object(server, "_snapshot",
                               return_value=self._live_snap()), \
                mock.patch.object(server, "_pause_acquire_owner") as acq, \
                mock.patch.object(server, "_pause_release_owner") as rel:
            payload, code = server._human_dialog_payload(True, "takeover", "t-1")
            self.assertEqual(code, 200, payload)
            self.assertTrue(payload["dialog"]["open"])
            self.assertEqual(payload["dialog"]["kind"], "takeover")
            acq.assert_not_called()  # 悬停是接管 sentinel 的，弹窗不动暂停链
            # SW2/SW1 按下沿照常落成一次性事件（快照 active_human_dialog 给网页消费）
            self.assertTrue(server._human_dialog_button("confirm"))
            payload, code = server._human_dialog_payload(False)
            self.assertEqual(code, 200, payload)
            self.assertFalse(payload["dialog"]["open"])
            rel.assert_not_called()

    def test_takeover_dialog_wrong_task_rejected(self):
        # 双开关：busy/live 的 task 变化后弹窗不可绑定（防实体键改错任务）。
        with mock.patch.object(server, "_snapshot",
                               return_value={"busy": True, "active_task_id": "t-2"}):
            payload, code = server._human_dialog_payload(True, "takeover", "t-1")
        self.assertEqual(code, 409, payload)


class TakeoverHoldTests(unittest.TestCase):
    """并行接管 + 「接管理由必填」的二次确认（POST /takeover/hold）：

    - active 并行接管 + 必填开 → 200：厂商遥操 STOP（人工运动立即中断、
      机械臂原地悬停），phase 回扣 requested + awaiting_reason，理由清空——
      之后 /takeover/reason 非空提交按既有扣门链路解除（gate_released），
      run 线程重新拉起遥操；空提交照旧 400。
    - 拒侧：必填关 / 非模型 run / 非 active 阶段 / modal 模式一律 409；
      厂商 STOP 未落地 → 500 且相位不动（避免驱动权悬空）。
    """

    def setUp(self):
        self._active_saved = dict(server._active)
        self._takeover_saved = dict(server._takeover)
        self._teleop_saved = dict(server._teleop_state)
        self._runs_tmp = tempfile.TemporaryDirectory()
        self._runs_patch = mock.patch.object(
            server, "RUNS_ROOT", self._runs_tmp.name)
        self._runs_patch.start()

    def tearDown(self):
        self._runs_patch.stop()
        self._runs_tmp.cleanup()
        server._active.clear()
        server._active.update(self._active_saved)
        server._takeover.clear()
        server._takeover.update(self._takeover_saved)
        server._teleop_state.clear()
        server._teleop_state.update(self._teleop_saved)

    def _start_parallel_active(self, *, parallel=True, required=True):
        with server._state_lock:
            server._active["instruction"] = "pick the cube"
            server._active["task_id"] = "t-1"
            server._active["run_mode"] = "joint"
            server._active["execution_scheme"] = "model"
            server._active["takeover_parallel_reason"] = parallel
            server._active["takeover_reason_required"] = required
            server._takeover.update({
                "task_id": "t-1",
                "phase": "active",
                # _takeover_payload 受理时按快照写 reason_mode=parallel；
                # 缺 None 兼容起点（如未正规受理的状态仿真）。
                "reason_mode": "parallel" if parallel else "modal",
                "awaiting_reason": False,
                "reason": None,
                "session_id": "takeover-hold-test",
                "source": "test",
                "requested_at": 1.0,
                "active_at": 2.0,
            })
            server._teleop_state.update({
                "active": True, "task_id": "t-1", "started_at": 2.0})

    def test_hold_rejects_when_not_required(self):
        self._start_parallel_active(required=False)
        with mock.patch.object(server, "_teleop_stop") as stop:
            payload, code = server._takeover_hold_payload()
        self.assertEqual(code, 409, payload)
        stop.assert_not_called()
        self.assertEqual(server._takeover["phase"], "active")
        self.assertFalse(server._takeover["awaiting_reason"])

    def test_hold_rejects_wrong_phase_and_modal(self):
        self._start_parallel_active()
        with server._state_lock:
            server._takeover["phase"] = "requested"
        payload, code = server._takeover_hold_payload()
        self.assertEqual(code, 409, payload)
        self._start_parallel_active(parallel=False)
        payload, code = server._takeover_hold_payload()
        self.assertEqual(code, 409, payload)
        self.assertEqual(server._takeover["phase"], "active")
        self.assertFalse(server._takeover["awaiting_reason"])

    def test_hold_when_idle_rejected(self):
        with server._state_lock:
            server._active["instruction"] = None
            server._active["task_id"] = None
        payload, code = server._takeover_hold_payload()
        self.assertEqual(code, 409, payload)

    def test_hold_failure_keeps_active_phase(self):
        self._start_parallel_active()
        with mock.patch.object(
                server, "_rap_teleop",
                mock.Mock(stop=mock.Mock(side_effect=RuntimeError("RAP down")))):
            payload, code = server._takeover_hold_payload()
        self.assertEqual(code, 500, payload)
        # 厂商 STOP 未落地绝不改相位——机械臂所有权不能悬空。
        self.assertEqual(server._takeover["phase"], "active")
        self.assertFalse(server._takeover["awaiting_reason"])
        self.assertTrue(server._teleop_state["active"])

    def test_hold_stops_teleop_and_gates_reason(self):
        self._start_parallel_active()
        with mock.patch.object(server, "_rap_teleop", mock.Mock()) as motion:
            payload, code = server._takeover_hold_payload()
        self.assertEqual(code, 200, payload)
        self.assertTrue(payload["awaiting_reason"])
        self.assertEqual(payload["takeover"], "requested")
        motion.stop.assert_called_once_with()  # 厂商遥操 STOP
        # 遥操释放 + 相位回扣 + 扣门扣上 + 理由清空。
        self.assertFalse(server._teleop_state["active"])
        self.assertEqual(server._takeover["phase"], "requested")
        self.assertTrue(server._takeover["awaiting_reason"])
        self.assertIsNone(server._takeover["phase"] and server._takeover["reason"])
        self.assertIsNone(server._takeover["active_at"])
        self.assertTrue(server._snapshot()["takeover"]["awaiting_reason"])

        # 扣门中：空理由照旧 400（理由必填）。
        headers = {"X-Task-Id": "t-1"}
        payload, code = server._takeover_reason_payload(b"", headers)
        self.assertEqual(code, 400)
        self.assertTrue(server._takeover["awaiting_reason"])

        # 非空理由按既有扣门链路解除——run 线程随后重新拉起遥操。
        headers["X-Asr-Text"] = "模型把苹果抓进错盘子"
        payload, code = server._takeover_reason_payload(b"", headers)
        self.assertEqual(code, 200, payload)
        self.assertTrue(payload["gate_released"])
        self.assertFalse(server._takeover["awaiting_reason"])
        self.assertEqual(server._takeover["reason"], "模型把苹果抓进错盘子")


if __name__ == "__main__":
    unittest.main()
