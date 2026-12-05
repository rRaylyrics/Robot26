#!/usr/bin/env python3
"""发车拒绝回执（2026-09-15 用户定调）单测。

场景：机器人状态轮询失败 / busy 时 /run 被拒——503/409 早已存在，这里钉死
新增的邮件回执契约：

1. 预检失败（GetState 抛）→ 503 + outbox 落一条 task_result
   （verdict=error、stopped_by=rejected_state_poll、elapsed_s=0）；
2. busy → 409 + stopped_by=rejected_busy 回执；
3. Agent 任务（带 brain_url/brain_id）→ 回执 POST 到大脑一次（post_envelope）；
4. 网页任务（无 brain_url）→ 只落 outbox 自留（不 POST）；
5. 回执失败绝不吞掉拒绝响应（helper 全程 try 包裹）。
"""

from __future__ import annotations

import json
import sys
import threading
import time
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

PLATFORM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM_DIR))
sys.path.append(str(PLATFORM_DIR.parent / "motion"))

import mail  # noqa: E402
import run_request  # noqa: E402
import server  # noqa: E402
from client.http_api import create_server


def _fake_vla_backends():
    """固定假 VLA 白名单（同 test_run_request 形状）：default/by_id/options。"""
    return {
        "default": "sim",
        "by_id": {"sim": {}, "pi0": {}},
        "options": [{"id": "sim"}, {"id": "pi0"}],
    }


# 与 test_run_request.BASE_REQ 同款：缺省 env 无 VLM 时需要显式判定配置；
# Link 缺省 monitor=mid_term，监视模型三件套（与判定解耦）同样带齐。
BASE_REQ = {
    "instruction": "把香蕉放进碗里",
    "vlm_base_url": "http://vlm.local:8000",
    "vlm_model": "kimi-vlm",
    "monitor_vlm_base_url": "http://monitor.local:8000",
    "monitor_vlm_model": "monitor-vlm",
    "cycles": 5,
}


class RunRejectNoticeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._log = mock.patch.object(server.Handler, "log_message",
                                     lambda self, fmt, *args: None)
        cls._log.start()
        cls.httpd = create_server("127.0.0.1", 0)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)
        cls._log.stop()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.outbox = Path(self.tmp.name) / "mail_outbox.jsonl"
        patches = [
            mock.patch.object(server, "_run_lock", threading.Lock()),
            mock.patch("trajectory_replay.is_busy", return_value=False),
            mock.patch.object(server, "MAIL_OUTBOX", str(self.outbox)),
            mock.patch.object(server, "_vla_backends", _fake_vla_backends),
            # 回执用的一次性 Mailer 不挂持久重试队列（mail_node 返回 (stub, None)）。
            mock.patch.object(server, "mail_node",
                              lambda: (None, None)),
            # 发车链绝不真跑：本文件只测拒绝路径。
            mock.patch.object(server, "_launch_run",
                              mock.MagicMock(return_value={"done": True})),
            # VLA 白名单重绑固定假注册表（同 test_run_request 的做法）：
            # 本机出厂空注册表会在 parse 阶段 400，走不到要测的拒绝闸。
            mock.patch.object(run_request, "_vla_backends",
                              _fake_vla_backends),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _post_run(self, body):
        request = urllib.request.Request(
            self.base + "/run", data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            value = json.loads(exc.read().decode())
            return exc.code, value

    def _outbox_mails(self):
        if not self.outbox.exists():
            return []
        with self.outbox.open(encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def _wait_notices(self, stopped_by, timeout_s=3.0):
        """回执在 4xx/5xx 响应**之后**异步落盘（先回操作台、再写邮件）——
        读到为止的短轮询，避免竞态把正确的回执读丢。"""
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            mails = [m for m in self._outbox_mails()
                     if m.get("stopped_by") == stopped_by]
            if mails:
                return mails
            time.sleep(0.05)
        return []

    def _free_run_lock(self):
        try:
            server._run_lock.release()
        except RuntimeError:
            pass

    def test_preflight_reject_503_and_notice(self):
        self._free_run_lock()
        with mock.patch.object(
                server, "_preflight_robot_state",
                side_effect=RuntimeError(
                    "No recent end_pose data available")):
            code, body = self._post_run(dict(BASE_REQ))
        self.assertEqual(code, 503)
        self.assertIn("机器人状态预检失败", body["error"])
        notices = self._wait_notices("rejected_state_poll")
        self.assertEqual(len(notices), 1, "拒绝必须恰好落一封回执")
        notice = notices[0]
        self.assertEqual(notice["event"], "task_result")
        self.assertEqual(notice["verdict"], "error")
        self.assertFalse(notice["success"])
        self.assertEqual(notice["elapsed_s"], 0.0, "run 从未开始，elapsed 恒 0")
        self.assertIn("状态轮询失败", notice["report"])
        server._launch_run.assert_not_called()

    def test_busy_reject_409_and_notice(self):
        self._free_run_lock()
        acquired = server._run_lock.acquire(blocking=False)
        self.assertTrue(acquired)
        self.addCleanup(self._free_run_lock)
        # busy 闸先于预检：预检这里给成通过也不该走到。
        with mock.patch.object(server, "_preflight_robot_state",
                               mock.MagicMock()):
            code, body = self._post_run(dict(BASE_REQ))
        self.assertEqual(code, 409)
        notices = self._wait_notices("rejected_busy")
        self.assertEqual(len(notices), 1)
        server._launch_run.assert_not_called()

    def test_agent_run_notice_posts_to_brain(self):
        self._free_run_lock()
        posted = []
        # post_envelope 补丁必须持久到回执真正发出（回执在 HTTP 响应之后异步
        # 执行，with 块会先退出）。
        patcher = mock.patch.object(
            mail, "post_envelope",
            lambda url, envelope, timeout_s: posted.append(url) or "ok")
        patcher.start()
        self.addCleanup(patcher.stop)
        with mock.patch.object(
                server, "_preflight_robot_state",
                side_effect=RuntimeError("UNAVAILABLE")):
            code, _ = self._post_run({
                **BASE_REQ,
                "brain_url": "http://brain.local:5057/inbox",
                "brain_id": "brain-77",
            })
        self.assertEqual(code, 503)
        notice = self._wait_notices("rejected_state_poll")[0]
        self.assertEqual(notice["to"], "brain-77")
        self.assertEqual(posted, ["http://brain.local:5057/inbox"],
                         "Agent 任务回执必须 POST 回大脑")

    def test_web_run_notice_spools_only_without_brain(self):
        self._free_run_lock()
        posted = []
        patcher = mock.patch.object(
            mail, "post_envelope",
            lambda url, envelope, timeout_s: posted.append(url) or "ok")
        patcher.start()
        self.addCleanup(patcher.stop)
        with mock.patch.object(
                server, "_preflight_robot_state",
                side_effect=RuntimeError("UNAVAILABLE")):
            code, _ = self._post_run(dict(BASE_REQ))
        self.assertEqual(code, 503)
        self.assertTrue(self._wait_notices("rejected_state_poll"),
                        "网页任务回执必须落 outbox 自留")
        self.assertEqual(posted, [], "网页任务无收件人：回执只落 outbox 自留")


if __name__ == "__main__":
    unittest.main()
