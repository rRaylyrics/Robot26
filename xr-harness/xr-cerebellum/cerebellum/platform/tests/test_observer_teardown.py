"""Observer teardown cannot wait on motion admission or leak TERM-resistant children."""
import subprocess
import sys
import time
from unittest.mock import Mock

from launch.runtime_support import _reap_observer, _signal_observer_stop


def test_signal_never_waits_for_observer_exit():
    proc = Mock()
    proc.poll.return_value = None
    _signal_observer_stop(proc)
    proc.terminate.assert_called_once_with()
    proc.wait.assert_not_called()
    proc.kill.assert_not_called()


def test_observer_exit_race_is_harmless():
    proc = Mock()
    proc.poll.return_value = None
    proc.terminate.side_effect = ProcessLookupError
    _signal_observer_stop(proc)
    proc.wait.assert_not_called()


def test_kill_is_bounded_if_os_cannot_reap(capsys):
    proc = Mock(pid=123)
    proc.wait.side_effect = subprocess.TimeoutExpired('observer', 1)
    _reap_observer(proc)
    proc.kill.assert_called_once_with()
    assert [call.kwargs['timeout'] for call in proc.wait.call_args_list] == [0.25, 1]
    assert 'still awaiting reap' in capsys.readouterr().out


def test_term_resistant_real_observer_is_killed_and_reaped():
    proc = subprocess.Popen(
        [sys.executable, '-u', '-c',
         'import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); '
         'print("ready", flush=True); time.sleep(60)'],
        stdout=subprocess.PIPE, text=True,
    )
    try:
        assert proc.stdout.readline().strip() == 'ready'
        _signal_observer_stop(proc)
        assert proc.poll() is None
        started = time.monotonic()
        _reap_observer(proc)
        assert proc.returncode is not None
        assert time.monotonic() - started < 2
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2)
        proc.stdout.close()
