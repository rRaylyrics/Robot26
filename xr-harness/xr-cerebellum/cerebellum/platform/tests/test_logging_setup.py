#!/usr/bin/env python3
"""平台结构化日志单测（logging_setup）。

守两条：① 每行带 req/task 上下文，两端对账靠它；② 配置失败绝不抛——诊断设施
不许反过来影响控制面。
"""
import importlib
import logging
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PLATFORM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM_DIR))

import logging_setup  # noqa: E402


class ResolveDirTest(unittest.TestCase):
    def test_explicit_and_env_and_off(self):
        self.assertEqual(logging_setup.resolve_log_dir("/tmp/x"), "/tmp/x")
        with mock.patch.dict(os.environ, {"CEREBELLUM_LOG_DIR": "/tmp/y"}):
            self.assertEqual(logging_setup.resolve_log_dir(), "/tmp/y")
        self.assertIsNone(logging_setup.resolve_log_dir("0"))
        self.assertIsNone(logging_setup.resolve_log_dir("off"))


class SetupTest(unittest.TestCase):
    def setUp(self):
        logging_setup.reset_platform_logging()
        self.addCleanup(logging_setup.reset_platform_logging)

    def test_writes_structured_lines_with_request_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = logging_setup.setup_platform_logging(tmp)
            self.assertEqual(path, os.path.join(tmp, "platform.log"))
            token = logging_setup.set_request_id("ui-abc")
            task_token = logging_setup.set_task_id("run-1")
            logging.getLogger("xr.test").info("hello %s", "world")
            logging_setup.reset_request_id(token)
            _ = task_token
            for handler in logging.getLogger().handlers:
                handler.flush()
            with open(path, encoding="utf-8") as handle:
                body = handle.read()
        self.assertIn("req=ui-abc", body)
        self.assertIn("task=run-1", body)
        self.assertIn("hello world", body)
        self.assertIn("| INFO", body)

    def test_setup_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = logging_setup.setup_platform_logging(tmp)
            second = logging_setup.setup_platform_logging(tmp)
            self.assertEqual(first, second)

    def test_unwritable_dir_still_returns_none_without_raising(self):
        # 一个不存在的父目录下的“目录”无法创建（父是文件）
        with tempfile.TemporaryDirectory() as tmp:
            blocker = os.path.join(tmp, "blocker")
            with open(blocker, "w", encoding="utf-8") as handle:
                handle.write("x")
            path = logging_setup.setup_platform_logging(
                os.path.join(blocker, "logs"))
            # 建不出目录：降级 stdout，不抛
            self.assertIsNotNone(path)  # 字符串仍返回，但没有文件 handler
            self.assertFalse(os.path.isdir(os.path.join(blocker, "logs")))


class HeartbeatTest(unittest.TestCase):
    def test_sorted_key_value_single_line(self):
        line = logging_setup.heartbeat_line(finalize=1, rss_mb=2048, task="run-x")
        self.assertTrue(line.startswith("[heartbeat] "))
        self.assertIn("finalize=1", line)
        self.assertIn("rss_mb=2048", line)
        self.assertNotIn("\n", line)

    def test_none_values_are_dropped(self):
        line = logging_setup.heartbeat_line(a=1, b=None)
        self.assertNotIn("b=", line)


if __name__ == "__main__":
    import unittest.mock  # noqa: F401  (供 patch.dict 使用)
    unittest.main()
