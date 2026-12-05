"""激活期瞬态重试：停止/上一个会话刚收起时，厂商 RPC 的 deadline 不该判死一个 cycle。

现场（2026-09-10 部署实测）：操作员停止上一个 run 后立即重跑，cycle 0 报
"failed to activate vendor_sdk control: ... DEADLINE_EXCEEDED"；平台的自动重试又
撞上正在收尾的动作锁（"another motion operation is active"），白丢 3 拍才恢复。
本文件锁住修复后的语义：瞬态（DEADLINE_EXCEEDED / UNAVAILABLE）短退避重发，
厂商明确拒绝照旧立刻抛。
"""

from __future__ import annotations

import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

RPC_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RPC_ROOT))

from backend.control_mixin import ControlMixin  # noqa: E402
from backend.session_mixin import SessionMixin  # noqa: E402


class _RpcFailure(Exception):
    """假的 grpc.RpcError：只带 code()，取值与 grpc.StatusCode.name 同形。"""

    def __init__(self, code_name: str):
        super().__init__(f"rpc failed: {code_name}")
        self._code_name = code_name

    def code(self):  # noqa: D102 - 与 grpc 同形状
        return self._code_name


class _ActivationHarness(ControlMixin, SessionMixin):
    """只装 begin_control 需要的最小骨架；厂商 RPC 全部换成可编排的假 call。"""

    def __init__(self, *, work_mode_failures=0, heartbeat_failures=0, attempts=3):
        self._control_lock = threading.RLock()
        self._state_lock = threading.RLock()
        self._closed = False
        self._control_active = False
        self._control_client_id = ""
        self._control_idle_timer = None
        self._control_generation = 0
        self._control_idle_grace_s = 0.0
        self._heartbeat_thread = None
        self._heartbeat_stop = threading.Event()
        self._heartbeat_error = ""
        self._heartbeat_interval_s = 60.0
        self._rpc_timeout_s = 0.01
        self._mode_settle_s = 0.0
        self._activation_retry_attempts = attempts
        self._activation_retry_delay_s = 0.0
        self._replay_master_follow_active = False
        self._master_follow_active = False
        self._state_cache = None
        self._state_cache_unix_ms = 0.0
        self.work_mode_calls = 0
        self.manipulator_calls = 0
        self.heartbeat_calls = 0
        self._work_mode_failures = work_mode_failures
        self._heartbeat_failures = heartbeat_failures

    # ── 假厂商 RPC（签名与 grpc 一元调用一致：call(request, timeout=...)）──
    def _heartbeat(self, request, timeout=None):
        self.heartbeat_calls += 1
        if self.heartbeat_calls <= self._heartbeat_failures:
            raise _RpcFailure("DEADLINE_EXCEEDED")
        return SimpleNamespace(success=True)

    def _set_work_mode(self, request, timeout=None):
        self.work_mode_calls += 1
        if self.work_mode_calls <= self._work_mode_failures:
            raise _RpcFailure("DEADLINE_EXCEEDED")
        return SimpleNamespace(is_success=True, error_message="", error_code=0)

    def _set_manipulator_mode(self, request, timeout=None):
        self.manipulator_calls += 1
        return SimpleNamespace(is_success=True, error_message="", error_code=0)

    # ── begin_control 依赖的其余骨架 ──
    def _ensure_sdk_task_running(self, timeout_s=6.0):
        return None

    def _master_follow_engage(self, force=False):
        return None

    def _build_state_snapshot(self):
        return None

    def _ensure_state_refresher(self):
        return None


class ControlActivationRetryTest(unittest.TestCase):
    def test_transient_deadline_is_retried_until_success(self):
        harness = _ActivationHarness(work_mode_failures=2)
        harness.begin_control("rpc-motion")
        self.assertEqual(harness.work_mode_calls, 3, "两次瞬态后第三次应成功")
        self.assertTrue(harness._control_active)
        harness.end_control("test_done")

    def test_activation_heartbeat_tolerates_one_transient(self):
        harness = _ActivationHarness(heartbeat_failures=1)
        harness.begin_control("rpc-motion")
        self.assertEqual(harness.heartbeat_calls, 2)
        self.assertTrue(harness._control_active)
        harness.end_control("test_done")

    def test_retry_budget_is_bounded_then_raises(self):
        harness = _ActivationHarness(work_mode_failures=9, attempts=2)
        with self.assertRaises(Exception):
            harness.begin_control("rpc-motion")
        self.assertEqual(harness.work_mode_calls, 2, "重试预算用完即抛，不再多打")
        self.assertFalse(harness._control_active)

    def test_non_transient_error_is_not_retried(self):
        harness = _ActivationHarness()

        def _busy(request, timeout=None):
            harness.work_mode_calls += 1
            raise _RpcFailure("RESOURCE_EXHAUSTED")

        harness._set_work_mode = _busy
        with self.assertRaises(Exception):
            harness.begin_control("rpc-motion")
        self.assertEqual(harness.work_mode_calls, 1, "厂商拒绝不重试")


if __name__ == "__main__":
    unittest.main()
