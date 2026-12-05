"""Agent 操作公告（agent_announce，2026-10-27）。

现场来龙去脉：用户让 Agent 用 MCP 把「录制视频」关掉——后端真的生效了
（/settings recording=false、磁盘文件也改了），但页面上那个开关还是亮的，用户
回了一句「还是在呀」。根因有两层：

1. 页面显示的是**本机草稿**（localStorage 优先于服务端默认），不会跟着平台默认走；
2. 平台没有任何「刚才有人（不是人）改了配置」的推送。

用户要的解法：「能不能出个吐司气泡，网页右上角提示……实时联动的在页面上立马
显示，并且提示做了什么」。

本测试钉住**服务端这一半**：
  * 写操作成功 → 记公告（path/before/after/applies 都在）；
  * 写操作失败/回滚 → **不**记（页面不该提示一个没生效的改动）；
  * 增量游标语义（since 只回新的，不重复弹）；
  * 环形有界；
  * 公告是旁路：任何内部异常都不能把成功的主操作变成失败。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent  # cerebellum/platform
sys.path.insert(0, str(ROOT))
# 导入顺序与 test_agent_surface.py 一致：control_plane 必须先于 server/domains
# （否则 domains 侧的 control_plane 会被当成另一个模块重复初始化，循环导入）。
import control_plane  # noqa: E402,F401
import server  # noqa: E402,F401  (agent_surface 经 sys.modules["server"] 取宿主)
import agent_announce  # noqa: E402
from domains import agent_surface  # noqa: E402


class AnnouncementRingTests(unittest.TestCase):
    def setUp(self):
        agent_announce.__dict__["_SEQ"] = 0
        agent_announce._ITEMS.clear()

    def test_records_one_row_per_change(self):
        rows = agent_announce.announce(
            [{"path": "settings.recording", "before": True, "after": False,
              "applies": "now"}],
            actor="mcp-client", tool="platform_write")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["path"], "settings.recording")
        self.assertIs(row["before"], True)
        self.assertIs(row["after"], False)
        self.assertEqual(row["applies"], "now")
        self.assertEqual(row["actor"], "mcp-client")
        self.assertEqual(row["seq"], 1)

    def test_empty_entries_is_noop(self):
        self.assertEqual(agent_announce.announce([]), [])
        self.assertEqual(agent_announce.announce(None), [])

    def test_entries_without_path_are_skipped(self):
        rows = agent_announce.announce([{"before": 1, "after": 2}, {"path": ""}])
        self.assertEqual(rows, [])

    def test_long_values_are_truncated(self):
        """吐司不是日志：几百 KB 的 JSON 不许原样塞进页面。"""
        huge = {"k": "x" * 5000}
        row = agent_announce.announce([{"path": "settings.monitor_params",
                                        "before": None, "after": huge}])[0]
        self.assertLessEqual(len(str(row["after"])), agent_announce._MAX_VALUE_CHARS + 1)

    def test_ring_is_bounded(self):
        for index in range(agent_announce.MAX_ENTRIES + 40):
            agent_announce.announce([{"path": f"settings.k{index}",
                                      "before": 0, "after": 1}])
        snap = agent_announce.snapshot(limit=1000)
        self.assertEqual(len(snap["entries"]), agent_announce.MAX_ENTRIES)
        # 保留的是最新的那一批
        self.assertEqual(snap["entries"][-1]["path"],
                         f"settings.k{agent_announce.MAX_ENTRIES + 39}")


class AnnouncementCursorTests(unittest.TestCase):
    def setUp(self):
        agent_announce.__dict__["_SEQ"] = 0
        agent_announce._ITEMS.clear()

    def test_since_returns_only_new(self):
        first = agent_announce.announce([{"path": "settings.a", "before": 0, "after": 1}])
        cursor = first[-1]["seq"]
        agent_announce.announce([{"path": "settings.b", "before": 0, "after": 1}])
        delta = agent_announce.since(cursor)
        self.assertEqual([row["path"] for row in delta["entries"]], ["settings.b"])
        self.assertEqual(delta["cursor"], cursor + 1)

    def test_since_with_latest_cursor_returns_nothing(self):
        """重复轮询不许重复弹。"""
        agent_announce.announce([{"path": "settings.a", "before": 0, "after": 1}])
        cursor = agent_announce.snapshot()["cursor"]
        self.assertEqual(agent_announce.since(cursor)["entries"], [])

    def test_since_accepts_garbage(self):
        agent_announce.announce([{"path": "settings.a", "before": 0, "after": 1}])
        for bad in ("", None, "abc", -5):
            with self.subTest(bad=bad):
                self.assertTrue(agent_announce.since(bad)["ok"])

    def test_snapshot_is_recent_n(self):
        for index in range(5):
            agent_announce.announce([{"path": f"settings.k{index}", "before": 0, "after": 1}])
        snap = agent_announce.snapshot(limit=2)
        self.assertEqual([row["path"] for row in snap["entries"]],
                         ["settings.k3", "settings.k4"])


class AnnouncementNeverBreaksWriteTests(unittest.TestCase):
    """公告是旁路：它挂了也不能让已经成功的主操作变成失败。"""

    def test_broken_announce_returns_empty_not_raise(self):
        with mock.patch.object(agent_announce, "_MAX_VALUE_CHARS",
                               create=True) as _:
            # 直接打坏内部状态：_short 会被调用，异常必须被吞
            with mock.patch.object(agent_announce, "_short",
                                   side_effect=RuntimeError("boom")):
                self.assertEqual(
                    agent_announce.announce([{"path": "settings.a", "after": 1}]),
                    [])


class AnnouncementRouteTests(unittest.TestCase):
    def test_route_registered_before_proxy(self):
        """GET /agent-announcements 必须在通用反代之前分发，否则会被代理吞掉。"""
        source = (Path(__file__).resolve().parents[1]
                  / "routes" / "get_dispatch_mixin.py").read_text(encoding="utf-8")
        marker = 'if path == "/agent-announcements":'
        self.assertIn(marker, source)
        # since 游标支持
        self.assertIn("agent_announce.since(", source)
        self.assertIn("agent_announce.snapshot(", source)


class AnnouncementIntegratedWriteTests(unittest.TestCase):
    """平台写路径真的会记公告（端到端：调 platform_write_payload）。

    用真实 settings_store 的持久化链（只换 SETTINGS_PATH 到临时目录），不 mock
    模块级 _settings——那是全平台共享状态，mock 掉会污染同进程其他测试。
    """

    def setUp(self):
        agent_announce.__dict__["_SEQ"] = 0
        agent_announce._ITEMS.clear()

    def _write(self, changes, **kwargs):
        import tempfile
        from unittest import mock

        import data_sources.settings_store as settings_store

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(settings_store, "SETTINGS_PATH", f"{tmp}/settings.json"), \
                    mock.patch.object(settings_store, "SETTINGS_SECRETS_PATH", f"{tmp}/secrets.json"):
                # 前置：把 recording 置为 true，才能验证 before=True
                settings_store._post_settings({"recording": True})
                return agent_surface.platform_write_payload(
                    {"changes": changes, **kwargs}, actor="mcp-client")

    def test_successful_settings_write_announces(self):
        payload, code = self._write([{"path": "settings.recording", "value": False}])
        self.assertEqual(code, 200, payload)
        self.assertTrue(payload["ok"])
        # 回执里直接带公告游标：Agent 能知道「页面会不会收到提示」
        self.assertEqual(payload.get("announced"), 1)
        rows = agent_announce.snapshot()["entries"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["path"], "settings.recording")
        self.assertIs(rows[0]["before"], True)
        self.assertIs(rows[0]["after"], False)
        self.assertEqual(rows[0]["actor"], "mcp-client")
        self.assertEqual(rows[0]["applies"], "now")

    def test_validate_only_does_not_announce(self):
        """只校验不落盘——页面不该提示一个没生效的改动。"""
        payload, code = self._write(
            [{"path": "settings.recording", "value": False}], validate_only=True)
        self.assertEqual(code, 200, payload)
        self.assertEqual(agent_announce.snapshot()["entries"], [])


if __name__ == "__main__":
    unittest.main()
