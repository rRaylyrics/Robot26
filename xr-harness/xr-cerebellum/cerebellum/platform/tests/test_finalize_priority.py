#!/usr/bin/env python3
"""收尾让路默认 50ms 策略 + 真 SIGSTOP/SIGCONT 回归。

现场问题：默认 poll 0.5s 时，操作员刚点运行、motion 已经起跑，收尾编码进程
最多还能再抢 500ms CPU。这里钉死两件事：

1. 默认轮询是 50ms（构造函数已有的下限），且首拍立即判、stats 里看得到 poll_s；
2. 对真实本地 CPU 燃烧子进程 + tempfile/mmap 计数器，SIGSTOP 后进度必须真的停，
   SIGCONT（空闲放行或 yielder.stop）后必须继续。
"""

import mmap
import os
import signal
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

PLATFORM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM_DIR))
# motion 目录只 append：platform 必须盖住同名 server.py（与 test_finalize_gate 一致）。
sys.path.append(str(PLATFORM_DIR.parent / "motion"))

import recordings  # noqa: E402

_COUNTER_BYTES = 8
_BURNER = r"""
import mmap, struct, sys

path = sys.argv[1]
with open(path, "r+b") as handle:
    shared = mmap.mmap(handle.fileno(), 8)
    try:
        while True:
            value = struct.unpack("Q", shared[:8])[0] + 1
            shared[:8] = struct.pack("Q", value)
    finally:
        shared.close()
"""


def _wait_until(predicate, timeout, interval=0.01):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def _counter(shared):
    return struct.unpack("Q", shared[:_COUNTER_BYTES])[0]


def _counter_file(tmpdir):
    path = os.path.join(tmpdir, "finalize-priority-counter.bin")
    with open(path, "wb") as handle:
        handle.write(b"\0" * _COUNTER_BYTES)
    return path


def _spawn_burner(path):
    return subprocess.Popen(
        [sys.executable, "-c", _BURNER, path],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _wait_stopped(pid, timeout=3.0):
    """用 waitpid(WUNTRACED) 观察子进程真的进入 T 态（POSIX，无需 /proc/ps）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            got, status = os.waitpid(pid, os.WUNTRACED | os.WNOHANG)
        except ChildProcessError:
            return False
        if got == pid:
            return os.WIFSTOPPED(status)
        time.sleep(0.01)
    return False


def _cleanup_child(proc, yielder=None):
    """断言失败也必须先 SIGCONT（若挂起）再回收，绝不留下 T 态子进程。"""
    try:
        if yielder is not None:
            yielder.stop()
    finally:
        try:
            if proc.poll() is None:
                proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
            proc.wait(timeout=5.0)


class YieldDefaultPolicyTest(unittest.TestCase):
    def test_default_poll_is_50ms_and_visible_in_stats(self):
        self.assertEqual(recordings._FINALIZE_YIELD_POLL_S, 0.05)

        class _Proc:
            pid = 4242

            def poll(self):
                return None

        yielder = recordings._FinalizeYielder(_Proc(), lambda: 1e9)
        stats = yielder.stats()
        self.assertEqual(stats["poll_s"], 0.05)
        self.assertFalse(stats["enabled"])  # 没 start 就不该说自己在监督

    def test_first_check_runs_before_waiting_a_poll_interval(self):
        """首拍立即判：显式给 10s poll，仍须很快发出 SIGSTOP。"""
        kills = []

        class _Proc:
            pid = 4242

            def poll(self):
                return None

        yielder = recordings._FinalizeYielder(
            _Proc(), lambda: 0.0, poll_s=10.0, resume_s=6.0)
        with mock.patch.object(recordings.os, "kill",
                               side_effect=lambda pid, sig: kills.append((pid, sig))):
            yielder.start()
            try:
                # 功能证明，不卡 50ms 调度死线；旧实现要等满 10s。
                self.assertTrue(_wait_until(lambda: yielder.stops >= 1, 1.5))
            finally:
                yielder.stop()
        self.assertEqual(kills[0], (4242, signal.SIGSTOP))


@unittest.skipUnless(os.name == "posix", "SIGSTOP/SIGCONT require POSIX")
class RealSigstopRegressionTest(unittest.TestCase):
    def test_busy_probe_halts_a_real_encoder_and_idle_resumes_it(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = _counter_file(tmpdir)
            handle = open(path, "r+b")
            self.addCleanup(handle.close)
            shared = mmap.mmap(handle.fileno(), _COUNTER_BYTES)
            self.addCleanup(shared.close)
            proc = _spawn_burner(path)
            yielder = None
            try:
                self.assertTrue(
                    _wait_until(lambda: _counter(shared) > 0, 5.0),
                    "CPU burner never started counting")

                quiet = {"value": 0.0}
                yielder = recordings._FinalizeYielder(
                    proc, lambda: quiet["value"], resume_s=2.0).start()
                self.assertTrue(
                    _wait_until(lambda: yielder.stops >= 1, 5.0),
                    "busy probe never suspended the encoder")
                stopped = _wait_stopped(proc.pid)
                self.assertTrue(stopped, "SIGSTOP did not leave the child in T state")

                frozen = _counter(shared)
                time.sleep(0.25)
                self.assertEqual(
                    _counter(shared), frozen,
                    "counter advanced while the child was SIGSTOPped")

                quiet["value"] = 3.0  # >= resume_s，迟滞放行
                self.assertTrue(
                    _wait_until(lambda: yielder.resumes >= 1, 5.0),
                    "idle platform never resumed the encoder")
                self.assertTrue(
                    _wait_until(lambda: _counter(shared) > frozen, 5.0),
                    "counter did not advance after SIGCONT")
            finally:
                _cleanup_child(proc, yielder)

    def test_yielder_stop_sends_sigcont_and_leaves_no_stopped_child(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = _counter_file(tmpdir)
            handle = open(path, "r+b")
            self.addCleanup(handle.close)
            shared = mmap.mmap(handle.fileno(), _COUNTER_BYTES)
            self.addCleanup(shared.close)
            proc = _spawn_burner(path)
            yielder = None
            try:
                self.assertTrue(
                    _wait_until(lambda: _counter(shared) > 0, 5.0),
                    "CPU burner never started counting")

                yielder = recordings._FinalizeYielder(
                    proc, lambda: 0.0, resume_s=60.0).start()
                self.assertTrue(
                    _wait_until(lambda: yielder.stops >= 1, 5.0),
                    "busy probe never suspended the encoder")
                stopped = _wait_stopped(proc.pid)
                self.assertTrue(stopped, "SIGSTOP did not leave the child in T state")

                frozen = _counter(shared)
                time.sleep(0.25)
                self.assertEqual(_counter(shared), frozen)

                yielder.stop()
                self.assertFalse(yielder.paused)
                self.assertTrue(
                    _wait_until(lambda: _counter(shared) > frozen, 5.0),
                    "counter did not advance after yielder.stop SIGCONT")
            finally:
                _cleanup_child(proc, yielder)


if __name__ == "__main__":
    unittest.main()
