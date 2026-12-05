#!/usr/bin/env python3
"""One-shot child for the bounded motion prewarm worker.

Protocol (all local, inherited fds; no listening socket, no persisted job):

1. The parent spawns ``python -m launch.motion_prewarm_child`` with a pipe on
   stdin and one inherited ready/ack pipe (``CEREBELLUM_PREWARM_READY_FD``).
2. The child imports the entry module (production: ``motion_loop``) and its
   dependencies only, then writes ``READY <preimport_ms>`` to the ready pipe.
   It must not construct a bridge, load credentials, dial a service, emit a
   heartbeat or touch motion before assignment.
3. The child reads exactly one JSON line from stdin.  EOF before a complete
   line means the parent went away/closed the pool: exit without doing work.
4. For a job it binds the run's env and argv, chdirs to the run cwd, redirects
   stdout+stderr to the trusted run log, writes ``ASSIGNED``, then calls the
   entry point exactly once and exits with its return code.

Exceptions during the import go to the pre-assignment diagnostic log the parent
passes as stdout/stderr.  Exceptions after assignment go to the run log, exactly
like a cold ``python motion_loop.py`` invocation; nothing is swallowed.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import sys
import threading
import time

_READY_FD_ENV = "CEREBELLUM_PREWARM_READY_FD"
_MAX_JOB_BYTES = 8 * 1024 * 1024


def _write_line(fd: int, text: str) -> bool:
    data = (text + "\n").encode("utf-8")
    try:
        while data:
            written = os.write(fd, data)
            if written <= 0:
                return False
            data = data[written:]
    except OSError:
        return False
    return True


def _read_job():
    """Read exactly one JSON line; return ``None`` for EOF/partial input."""
    try:
        line = sys.stdin.buffer.readline(_MAX_JOB_BYTES)
    except (OSError, ValueError):
        return None
    if not line or not line.endswith(b"\n"):
        # EOF before a complete assignment line.  A partial line is deliberately
        # treated as no assignment; the parent will treat the missing ACK as an
        # uncertain assignment and will not cold-launch a second process.
        return None
    try:
        job = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(job, dict):
        return None
    argv = job.get("argv")
    env = job.get("env")
    cwd = job.get("cwd")
    log_path = job.get("log_path")
    if (not isinstance(argv, list) or not argv
            or not isinstance(env, dict)
            or not isinstance(cwd, str) or not cwd
            or not isinstance(log_path, str) or not log_path):
        return None
    return argv, env, cwd, log_path


def _bind_run_environment(job_env: dict, import_added: dict) -> None:
    """Replace the standby env with the exact run env, then restore import defaults.

    ``motion_loop`` sets ``CEREBELLUM_ROBOT_CONFIG`` with ``os.environ.setdefault``
    at import.  A cold process would have that key available to ``main()``; the
    child must preserve it when the run env does not explicitly carry it.
    """
    os.environ.clear()
    for key, value in job_env.items():
        os.environ[str(key)] = str(value)
    for key, value in import_added.items():
        if key not in os.environ:
            os.environ[key] = value


def _redirect_to_run_log(log_path: str) -> None:
    # Flush any import-time diagnostics to the pre-assignment log before fd 1/2
    # are repointed at the trusted run log.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:
            pass
    fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        os.dup2(fd, 1)
        os.dup2(fd, 2)
    finally:
        if fd > 2:
            os.close(fd)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--entry-module", default="motion_loop")
    parser.add_argument("--entry-main", default="main")
    parser.add_argument("--parent-pid", type=int, default=os.getppid())
    args = parser.parse_args(argv)

    raw_fd = os.environ.pop(_READY_FD_ENV, "")
    try:
        ready_fd = int(raw_fd)
    except (TypeError, ValueError):
        print(
            "[motion-prewarm-child] missing inherited ready fd",
            file=sys.stderr,
        )
        return 2

    # EOF cannot be consumed while an optional/native import is stuck. Keep
    # one idle-only guard so a crashed parent cannot leave an importing orphan.
    # Once assigned, the existing execution lifecycle owns stop and cleanup.
    parent_guard_stop = threading.Event()
    def watch_parent():
        while not parent_guard_stop.wait(0.1):
            if os.getppid() != args.parent_pid:
                os._exit(1)
    if os.getppid() != args.parent_pid:
        return 1
    parent_guard = threading.Thread(target=watch_parent, name="prewarm-parent", daemon=True)
    parent_guard.start()

    before_import = dict(os.environ)
    started = time.perf_counter()
    # Import-only: no bridge instance, config load, service dial, heartbeat or
    # motion.  Import failures propagate to the diagnostic log untranslated.
    module = importlib.import_module(args.entry_module)
    entry = getattr(module, args.entry_main)
    import_ms = max(0.0, (time.perf_counter() - started) * 1000.0)
    import_added = {
        key: value
        for key, value in os.environ.items()
        if key not in before_import
    }

    if not _write_line(ready_fd, f"READY {import_ms:.1f}"):
        return 1

    job = _read_job()
    if job is None:
        return 0
    job_argv, job_env, job_cwd, log_path = job

    import_added = dict(import_added)
    _bind_run_environment(job_env, import_added)
    os.environ.pop(_READY_FD_ENV, None)
    sys.argv = [str(item) for item in job_argv]
    os.chdir(job_cwd)
    _redirect_to_run_log(log_path)
    # ACK is sent only after env/argv/cwd/log are bound and no main() work has
    # started.  After this point the run owns the process like a cold launch.
    if not _write_line(ready_fd, "ASSIGNED"):
        # Parent ownership disappeared before entry. Never run an orphan job.
        return 1
    # Ownership has transferred: a later parent crash must not kill this
    # claimed worker; the existing run lifecycle owns stop/cleanup from here.
    parent_guard_stop.set()
    try:
        os.close(ready_fd)
    except OSError:
        pass

    parent_guard.join(timeout=0.2)
    result = entry()
    if result is None:
        return 0
    return int(result)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
