"""读面瘦身 + 入口校验 + tools/list 缓存的回归测试（2026-10-27）。

本轮修的是「Agent 读面」上的五个设计缺陷，这里把其中可在进程内验证的
三条钉死：

1. ``platform_read(sections="overview")`` 必须事名副其实的**摘要**——
   历史条目数组（收尾队列逐条、任务列表、录制包明细、整份参数拷贝）不该
   在每次默认读里被拖出来。实测 52KB → 21KB。
2. ``rap(op="state")`` 遇到未声明的能力要**在本机就拒**（400），不能把
   拼错的 capability 发到机器人那边换一个 502 + gRPC 堆栈回来。
3. ``GET /agent-surface?rap_full=true`` 的布尔是**字符串**，``is True``
   永远不成立——曾经因此让"完整能力目录"这个入口事实上不存在。
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve()
PLATFORM = HERE.parents[1]
if str(PLATFORM) not in sys.path:
    sys.path.insert(0, str(PLATFORM))

from domains import agent_surface  # noqa: E402
from domains import rap  # noqa: E402


class TruthyParamTests(unittest.TestCase):
    """GET query 里的布尔是字符串，判定必须认它们。"""

    def test_string_true_forms(self):
        for value in ("true", "True", "1", "yes", "on", True):
            self.assertTrue(agent_surface._truthy(value), value)

    def test_falsy_forms(self):
        for value in ("false", "0", "", None, False, "no", "off"):
            self.assertFalse(agent_surface._truthy(value), value)


class OverviewSlimmingTests(unittest.TestCase):
    """overview 的 ops/tasks/ui_config 必须是摘要，不是明细。"""

    def test_ops_drops_item_arrays_but_keeps_counts(self):
        ops = {
            "finalize_queue": {"ok": True, "total": 26, "done": 26, "failed": 0,
                               "counts": {"done": 26}, "items": [{"id": i} for i in range(26)]},
            "recordings": {"ok": True, "count": 12, "total": 12,
                           "recordings": [{"task_id": "t%d" % i} for i in range(12)]},
        }
        slim = agent_surface._slim_ops(ops)
        # 计数还在
        self.assertEqual(slim["finalize_queue"]["total"], 26)
        self.assertEqual(slim["finalize_queue"]["done"], 26)
        # 逐条明细没了
        self.assertNotIn("items", slim["finalize_queue"])
        self.assertNotIn("recordings", slim["recordings"])
        self.assertEqual(slim["recordings"]["count"], 12)

    def test_slim_ops_survives_missing_sections(self):
        # 平台刚起来、队列还没初始化时不能抛
        self.assertEqual(agent_surface._slim_ops({}), {})
        self.assertEqual(agent_surface._slim_ops(None), {})

    def test_ui_config_drops_duplicated_settings(self):
        ui = {"ok": True, "settings": {"judge_interval_s": 1.0},
              "plan_draft": ["a", "b"], "config": {"k": "v"},
              "ui_prefs": {"theme": "light"}}
        slim = agent_surface._slim_ui_config(ui)
        self.assertNotIn("settings", slim)
        self.assertNotIn("config", slim)
        self.assertEqual(slim["plan_draft"], ["a", "b"])
        self.assertEqual(slim["ui_prefs"], {"theme": "light"})


class MailTrimTests(unittest.TestCase):
    def test_trims_to_limit_and_reports_dropped(self):
        payload = {"out": [{"i": i} for i in range(120)], "in": []}
        trimmed = agent_surface._trim_mail(payload, 5)
        self.assertEqual(len(trimmed["out"]), 5)
        self.assertEqual(trimmed["dropped"], {"out": 115})
        self.assertIn("since", trimmed["note"])
        # 保留的是**最近**的（尾部），不是最老的
        self.assertEqual(trimmed["out"][-1]["i"], 119)

    def test_no_trim_when_under_limit(self):
        payload = {"out": [{"i": 0}], "in": []}
        self.assertNotIn("dropped", agent_surface._trim_mail(payload, 50))


class ReadTargetCapabilityTests(unittest.TestCase):
    """拼错的能力名必须在本机就拒，不发 RPC。"""

    def _fake_catalog(self):
        return {"runtimes": [{
            "id": "dual-arm-master-slave",
            "capabilities": [
                {"instance_id": "master_left", "capability": "state"},
                {"instance_id": "camera.front", "capability": "rgb"},
            ],
        }]}

    def test_unknown_capability_is_flagged(self):
        connection = {"id": "dual-arm-master-slave"}
        with mock.patch.object(rap, "rap_snapshot_payload",
                               return_value=self._fake_catalog()):
            flagged = rap._unavailable_read_targets(
                connection, [{"instance_id": "master_left", "capability": "get_state"}])
        self.assertEqual(flagged, [("master_left", "get_state")])

    def test_known_capability_passes(self):
        connection = {"id": "dual-arm-master-slave"}
        with mock.patch.object(rap, "rap_snapshot_payload",
                               return_value=self._fake_catalog()):
            self.assertEqual(
                rap._unavailable_read_targets(
                    connection, [{"instance_id": "master_left", "capability": "state"}]),
                [])

    def test_empty_catalog_never_blocks(self):
        """账本查不到 = 放行。宁可让机器人自己拒，也别把「查不到」当「不存在」。"""
        connection = {"id": "dual-arm-master-slave"}
        with mock.patch.object(rap, "rap_snapshot_payload", return_value={"runtimes": []}):
            self.assertEqual(
                rap._unavailable_read_targets(
                    connection, [{"instance_id": "x", "capability": "y"}]),
                [])

    def test_catalog_error_never_blocks(self):
        connection = {"id": "dual-arm-master-slave"}
        with mock.patch.object(rap, "rap_snapshot_payload", side_effect=RuntimeError("boom")):
            self.assertEqual(
                rap._unavailable_read_targets(
                    connection, [{"instance_id": "x", "capability": "y"}]),
                [])


class LiveActionSlotTests(unittest.TestCase):
    """零参数 action_status 回答「现在能不能再下发一条」。"""

    def test_busy_slot(self):
        import domains.status as status_domain
        with mock.patch.object(status_domain, "_snapshot", return_value={
                "busy": True, "active_task_id": "run-1",
                "active_instruction": "放纸巾", "active_plan_step": "第2步",
                "active_source": "card", "paused": False, "human_hold": False}):
            payload = rap._live_action_slot_payload()
        self.assertTrue(payload["busy"])
        self.assertFalse(payload["accepting_actions"])
        self.assertEqual(payload["active_task_id"], "run-1")
        self.assertIn("409", payload["note"])

    def test_idle_slot(self):
        import domains.status as status_domain
        with mock.patch.object(status_domain, "_snapshot", return_value={
                "busy": False, "active_task_id": None, "active_instruction": None,
                "active_plan_step": None, "active_source": None,
                "paused": False, "human_hold": False}):
            payload = rap._live_action_slot_payload()
        self.assertFalse(payload["busy"])
        self.assertTrue(payload["accepting_actions"])
        self.assertNotIn("runtime", payload)  # 不打 RPC


if __name__ == "__main__":
    unittest.main()
