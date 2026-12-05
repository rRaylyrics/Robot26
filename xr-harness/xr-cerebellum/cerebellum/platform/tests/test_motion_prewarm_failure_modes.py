"""Host failure probes for one-shot prewarm; no robot or model is constructed."""
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from launch import motion_prewarm
from cerebellum.platform.tests.test_motion_prewarm import (
    BASIC_ENTRY, PLATFORM, _base_env, _claim_args, _pool, _wait_until, _write_module,
)


def test_stopped_reader_cannot_block_job_write_beyond_assignment_deadline(tmp_path):
    module_dir = tmp_path / 'mod'
    _write_module(module_dir, 'fake_entry', BASIC_ENTRY)
    pool = _pool(tmp_path, module_dir, entry_module='fake_entry', assign_timeout_s=0.15)
    candidate = None
    thread = None
    failures = []
    try:
        pool.start()
        assert pool.wait_ready(5)
        candidate = pool._standby.proc
        os.kill(candidate.pid, signal.SIGSTOP)
        env = _base_env(module_dir)
        # Larger than the pipe capacity; SIGSTOP makes writes unable to drain.
        env['PREWARM_TEST_PADDING'] = 'x' * (2 * 1024 * 1024)
        def assign():
            try:
                pool.claim(env=env, **_claim_args(tmp_path, 'blocked'))
            except BaseException as exc:
                failures.append(exc)
        thread = threading.Thread(target=assign, daemon=True)
        thread.start()
        thread.join(3)
        assert not thread.is_alive(), 'job write ignored its assignment deadline'
        assert failures and isinstance(failures[0], motion_prewarm.PrewarmAssignmentError)
        assert pool.spawn_count == 1
        assert candidate.poll() is not None
    finally:
        if candidate is not None and candidate.poll() is None:
            candidate.kill()
            candidate.wait(timeout=3)
        if thread is not None:
            thread.join(3)
        pool.close()


def test_initializing_child_ignoring_term_is_reaped_without_blocking_cold_launch(tmp_path):
    module_dir = tmp_path / 'mod'
    marker = tmp_path / 'in-import'
    _write_module(module_dir, 'stuck_import', f'''
import signal,time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
Path({str(marker)!r}).touch()
time.sleep(60)
def main(): return 0
''')
    pool = _pool(tmp_path, module_dir, entry_module='stuck_import')
    candidate = None
    try:
        pool.start()
        assert _wait_until(lambda: marker.exists() and pool._standby is not None)
        candidate = pool._standby.proc
        started = time.monotonic()
        assert pool.claim(env=_base_env(module_dir), **_claim_args(tmp_path)) is None
        assert time.monotonic() - started < .5
        assert _wait_until(lambda: candidate.poll() is not None, timeout=2), 'idle child leaked'
    finally:
        if candidate is not None and candidate.poll() is None:
            candidate.kill()
            candidate.wait(timeout=3)
        pool.close()


def test_broken_assignment_ack_does_not_enter_main(tmp_path):
    module_dir = tmp_path / 'mod'
    marker = tmp_path / 'main-entered'
    _write_module(module_dir, 'entry_marker', f'''
from pathlib import Path
def main():
    Path({str(marker)!r}).touch()
    return 0
''')
    reader, writer = os.pipe()
    env = _base_env(module_dir)
    env['CEREBELLUM_PREWARM_READY_FD'] = str(writer)
    proc = subprocess.Popen(
        [sys.executable, '-m', 'launch.motion_prewarm_child', '--entry-module', 'entry_marker'],
        cwd=PLATFORM, env=env, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, pass_fds=(writer,),
    )
    os.close(writer)
    try:
        assert os.read(reader, 100).startswith(b'READY')
        os.close(reader)
        reader = None
        args = _claim_args(tmp_path)
        proc.communicate(json.dumps({k: args[k] for k in ['argv', 'cwd', 'log_path']} | {'env': env}).encode() + b'\n', timeout=5)
        assert proc.returncode != 0
        assert not marker.exists(), 'main ran although no parent could receive assignment ACK'
    finally:
        if reader is not None:
            os.close(reader)
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=3)


def test_parent_crash_during_import_leaves_no_running_standby(tmp_path):
    module_dir = tmp_path / 'mod'
    marker = tmp_path / 'import-entered'
    child_pid_file = tmp_path / 'child-pid'
    _write_module(module_dir, 'slow_import', f'''
import time
from pathlib import Path
Path({str(marker)!r}).touch()
time.sleep(60)
def main(): return 0
''')
    parent_code = f'''
import os,subprocess,sys,time
from pathlib import Path
r,w=os.pipe()
env=os.environ.copy()
env['CEREBELLUM_PREWARM_READY_FD']=str(w)
p=subprocess.Popen([sys.executable,'-m','launch.motion_prewarm_child',
 '--entry-module','slow_import','--parent-pid',str(os.getpid())],
 env=env,stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,pass_fds=(w,))
Path({str(child_pid_file)!r}).write_text(str(p.pid))
time.sleep(60)
'''
    parent = subprocess.Popen([sys.executable, '-c', parent_code], cwd=PLATFORM,
                              env=_base_env(module_dir))
    child_pid = None
    def child_exited():
        # Avoid spawning ps (sandbox-restricted); signal 0 only probes existence.
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        return False
    try:
        assert _wait_until(lambda: marker.exists() and child_pid_file.exists())
        child_pid = int(child_pid_file.read_text())
        parent.kill()
        parent.wait(timeout=3)
        assert _wait_until(child_exited, timeout=3), 'importing child survived parent crash'
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait(timeout=3)
        if child_pid and not child_exited():
            os.kill(child_pid, signal.SIGKILL)


def test_real_preimport_cannot_construct_bridge_load_config_or_connect(tmp_path):
    module_dir = tmp_path / 'mod'
    _write_module(module_dir, 'guarded_motion_import', '''
import socket,grpc
from cerebellum_robot import config,bridge

def forbidden(*args, **kwargs):
    raise AssertionError('preimport attempted runtime work')

socket.create_connection = forbidden
socket.socket.connect = forbidden
grpc.insecure_channel = forbidden
config.load_config = forbidden
bridge.ToolsetBridge.__init__ = forbidden
import motion_loop
main = motion_loop.main
''')
    pool = _pool(tmp_path, module_dir, entry_module='guarded_motion_import')
    try:
        pool.start()
        assert pool.wait_ready(5), pool.last_diagnostic_tail()
    finally:
        pool.close()


def test_real_motion_cli_keeps_validation_before_any_runtime_connection(tmp_path):
    module_dir = tmp_path / 'mod'
    module_dir.mkdir()
    pool = _pool(tmp_path, module_dir, entry_module='motion_loop')
    try:
        pool.start()
        assert pool.wait_ready(5), pool.last_diagnostic_tail()
        args = _claim_args(tmp_path, 'validation')
        args['argv'] = [str(PLATFORM / 'motion_loop.py'), 'validation only', '--cycles', '0']
        claimed = pool.claim(env=_base_env(module_dir), **args)
        assert claimed is not None
        assert claimed.proc.wait(timeout=5) == 2
        log = Path(args['log_path']).read_text()
        assert '--cycles must be in [1, 2000]' in log
        assert 'Traceback' not in log
    finally:
        pool.close()


def test_nonfinite_deadlines_use_bounded_defaults(monkeypatch):
    for value in ['inf', '-inf', 'nan']:
        monkeypatch.setenv('PREWARM_TIMEOUT_TEST', value)
        assert motion_prewarm._env_float('PREWARM_TIMEOUT_TEST', 5) == 5
