#!/usr/bin/env python3
"""Bounded, single-use preimported motion worker.

Why this exists
---------------
Cold-starting ``motion_loop.py`` imports the whole VLA/robot dependency tree
(grpc/protobuf, numpy/PIL, ``cerebellum_robot`` ...) before the loop can emit
its first startup event.  This module keeps **at most one** process per platform
that has already done those imports and is waiting on stdin.  A run *claims* it
by sending one JSON job; the child then binds the run's exact argv/env/cwd,
redirects stdout/stderr to the run log and calls ``motion_loop.main()`` **once**.
The child exits normally afterwards.  It is a one-shot worker, never reused for
a second task.

Hard boundaries
---------------
* Import-only prewarm: the child imports the entry module and waits.  It does
  not construct ``ToolsetBridge``, load config credentials, dial a service, run
  a ROS heartbeat, touch motion/control or infer a model before assignment.
* Normal ``subprocess.Popen``: the returned object supports the existing
  ``poll()/wait()/terminate()/kill()/pid`` lifecycle unchanged.  Claimed workers
  remain managed by the existing run thread and stop sentinel path.
* Cold fallback is allowed only while no job bytes have been sent.  Once any
  job bytes may have reached the child, an uncertain assignment raises
  :class:`PrewarmAssignmentError`; the caller must NOT launch a second process
  (that could duplicate motion).
* One idle standby at most.  Replenishment is initiated only after a run releases
  admission and aborts if motion became active before the spawn.  A bound thread
  per standby watches the ready/assigned handshake; there are no unbounded
  queues or worker pools.
* Parent close (clean shutdown or crash: stdin pipe closes) makes an idle child
  exit.  A claimed worker is deliberately no longer owned by this pool.

Import-time environment audit
-----------------------------
The child is spawned with the platform env snapshot from
``runtime_support._source_env()``.  The following names are read *while the
entry module tree is imported* and therefore cannot be changed safely after the
import (they are compared against the run env before a claim; any difference
forces a cold launch instead of pretending the prewarm is equivalent):

* ``CEREBELLUM_DATA_ROOT`` / ``CEREBELLUM_GROUNDINGS_ROOT`` --
  ``grounding`` freezes ``GROUNDINGS_ROOT = os.environ.get(...) / data_path(...)``
  at import.
* ``CEREBELLUM_ROBOT_CONFIG`` -- ``motion_loop`` uses ``os.environ.setdefault``
  at import.  The child reapplies keys added by that import when the run env
  does not carry them, but an explicit different value still means cold.
* ``PYTHONPATH`` -- import resolution (including ``launch`` itself and
  ``cerebellum_robot``) is fixed at import time.

The audited remaining repository settings are read lazily in ``main()`` or
inside client constructors. Interpreter and native numerical-library startup
settings are also fenced: changed hashing/encoding/thread settings use a cold
process rather than retaining the preimported process settings.  ``CEREBELLUM_PREWARM_READY_FD`` is an
internal, inherited pipe fd and is removed from the child environment before
``main()``.  No credentials, argv or env values are logged; the job itself
travels only over the inherited stdin pipe.

Environment switches
--------------------
* ``CEREBELLUM_MOTION_PREWARM=0/false/no/off`` -- opt out (default enabled only
  when the explicit production ``start_background_services()`` calls
  :func:`start`; importing ``server`` never starts a worker).
* ``CEREBELLUM_MOTION_PREWARM_READY_TIMEOUT_S`` -- bounded ready handshake
  (default 20 s).
* ``CEREBELLUM_MOTION_PREWARM_ASSIGN_TIMEOUT_S`` -- bounded assignment ACK
  (default 5 s).
* ``CEREBELLUM_MOTION_PREWARM_REPLENISH_DELAY_S`` -- short grace before a
  post-run replenish spawn checks the motion-active callback (default 0.25 s).
"""

from __future__ import annotations

import atexit
import json
import math
import os
import select
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

__all__ = [
    "Claim",
    "Pool",
    "PrewarmAssignmentError",
    "claim",
    "is_started",
    "last_diagnostic_tail",
    "replenish",
    "start",
    "stop",
]

_LOG_PREFIX = "[motion-prewarm]"

_ENV_ENABLE = "CEREBELLUM_MOTION_PREWARM"
_ENV_READY_TIMEOUT = "CEREBELLUM_MOTION_PREWARM_READY_TIMEOUT_S"
_ENV_ASSIGN_TIMEOUT = "CEREBELLUM_MOTION_PREWARM_ASSIGN_TIMEOUT_S"
_ENV_REPLENISH_DELAY = "CEREBELLUM_MOTION_PREWARM_REPLENISH_DELAY_S"
_ENV_READY_FD = "CEREBELLUM_PREWARM_READY_FD"

# Import-time frozen config: a claim whose run env differs on any of these is
# not equivalent to a cold launch. See the module docstring audit.
_IMPORT_FROZEN_ENV_KEYS = (
    "CEREBELLUM_DATA_ROOT",
    "CEREBELLUM_GROUNDINGS_ROOT",
    "CEREBELLUM_ROBOT_CONFIG",
    "PYTHONPATH",
    # Interpreter/native thread settings are also fixed before main().
    "PYTHONHOME", "PYTHONUTF8", "PYTHONIOENCODING", "PYTHONHASHSEED",
    "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS", "NUMEXPR_NUM_THREADS",
)

_DIAG_TAIL_MAX_BYTES = 4096


class PrewarmAssignmentError(RuntimeError):
    """Assignment became uncertain after job bytes may have been sent.

    The pool has already performed a bounded teardown of the candidate.  The
    caller must surface this as a launch failure; it must never cold-launch a
    second motion process for the same run.
    """


@dataclass(frozen=True)
class Claim:
    """A claimed, one-shot worker already running the run's motion loop."""

    proc: subprocess.Popen
    pid: int
    import_ms: float


@dataclass
class _Standby:
    proc: subprocess.Popen
    ready_fd: int
    diag_path: str
    entry_module: str
    entry_main: str
    ready: threading.Event = field(default_factory=threading.Event)
    assigned: threading.Event = field(default_factory=threading.Event)
    exited: threading.Event = field(default_factory=threading.Event)
    stop: threading.Event = field(default_factory=threading.Event)
    import_ms: float = 0.0
    error: str = ""
    watcher: Optional[threading.Thread] = None


@dataclass(frozen=True)
class _PoolConfig:
    python: str
    cwd: str
    base_env: dict
    diag_dir: str
    entry_module: str
    entry_main: str
    ready_timeout_s: float
    assign_timeout_s: float
    replenish_delay_s: float
    is_motion_active: Optional[Callable[[], bool]]


def _env_enabled() -> bool:
    raw = str(os.environ.get(_ENV_ENABLE, "1")).strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _env_float(name: str, default: float, minimum: float = 0.05) -> float:
    try:
        value = float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default
    if not math.isfinite(value) or value < minimum:
        return default
    return value


def _safe_close_stdin(proc: subprocess.Popen) -> None:
    stream = getattr(proc, "stdin", None)
    if stream is None:
        return
    try:
        stream.close()
    except Exception:
        pass


def _terminate_bounded(proc: subprocess.Popen, *, grace_s: float = 1.0) -> None:
    """Best-effort bounded terminate for pool-owned, not-yet-claimed children."""
    if proc.poll() is None:
        try:
            proc.terminate()
        except ProcessLookupError:
            pass
        except OSError:
            pass
    try:
        proc.wait(timeout=grace_s)
        return
    except subprocess.TimeoutExpired:
        pass
    except Exception:
        return
    if proc.poll() is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        except OSError:
            pass
        try:
            proc.wait(timeout=grace_s)
        except Exception:
            pass


def _write_assignment(stream, data: bytes, deadline: float) -> None:
    """Bound pipe writes as well as ACK waiting; a stopped child cannot drain."""
    fd = stream.fileno()
    os.set_blocking(fd, False)
    offset = 0
    try:
        while offset < len(data):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("prewarm job write deadline exceeded")
            _, writable, _ = select.select([], [fd], [], remaining)
            if not writable:
                raise TimeoutError("prewarm job write deadline exceeded")
            try:
                count = os.write(fd, data[offset:offset + 65536])
            except BlockingIOError:
                continue
            if count <= 0:
                raise BrokenPipeError("prewarm assignment pipe closed")
            offset += count
    finally:
        try:
            os.set_blocking(fd, True)
        except OSError:
            pass


def _diagnostic_tail(path: str, max_bytes: int = _DIAG_TAIL_MAX_BYTES) -> str:
    """Bounded tail of the pre-assignment diagnostic log (no job/env content)."""
    if not path:
        return ""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as handle:
            if size > max_bytes:
                handle.seek(size - max_bytes)
            data = handle.read(max_bytes)
    except OSError:
        return ""
    text = data.decode("utf-8", "replace").strip()
    if not text:
        return ""
    # Keep the log one-line and bounded; child tracebacks are still useful.
    return " | ".join(line.strip() for line in text.splitlines() if line.strip())[-600:]


class Pool:
    """Owns at most one idle standby and turns it into one claimed worker."""

    def __init__(
        self,
        *,
        python: str,
        cwd: str,
        base_env: dict,
        diag_dir: str,
        entry_module: str = "motion_loop",
        entry_main: str = "main",
        ready_timeout_s: Optional[float] = None,
        assign_timeout_s: Optional[float] = None,
        replenish_delay_s: Optional[float] = None,
        is_motion_active: Optional[Callable[[], bool]] = None,
    ) -> None:
        self._config = _PoolConfig(
            python=str(python),
            cwd=str(cwd),
            base_env=dict(base_env),
            diag_dir=str(diag_dir),
            entry_module=str(entry_module),
            entry_main=str(entry_main),
            ready_timeout_s=(
                float(ready_timeout_s)
                if ready_timeout_s is not None
                else _env_float(_ENV_READY_TIMEOUT, 20.0)
            ),
            assign_timeout_s=(
                float(assign_timeout_s)
                if assign_timeout_s is not None
                else _env_float(_ENV_ASSIGN_TIMEOUT, 5.0)
            ),
            replenish_delay_s=(
                max(0.0, float(replenish_delay_s))
                if replenish_delay_s is not None
                else _env_float(_ENV_REPLENISH_DELAY, 0.25, minimum=0.0)
            ),
            is_motion_active=is_motion_active,
        )
        self._lock = threading.Lock()
        self._standby: Optional[_Standby] = None
        self._spawning = False
        self._spawn_thread: Optional[threading.Thread] = None
        self._closing = False
        self._epoch = 0
        self._spawn_count = 0
        self._last_diag_path = ""
        self._last_error = ""

    # -- introspection (tests/ops; never logs job content) -----------------
    @property
    def spawn_count(self) -> int:
        with self._lock:
            return self._spawn_count

    def snapshot(self) -> dict:
        with self._lock:
            standby = self._standby
            spawning = self._spawning
        if standby is None:
            return {
                "pid": None,
                "ready": False,
                "assigned": False,
                "alive": False,
                "import_ms": None,
                "error": self._last_error,
                "spawning": spawning,
            }
        return {
            "pid": standby.proc.pid,
            "ready": standby.ready.is_set(),
            "assigned": standby.assigned.is_set(),
            "alive": standby.proc.poll() is None,
            "import_ms": standby.import_ms,
            "error": standby.error or self._last_error,
            "spawning": spawning,
        }

    def last_diagnostic_tail(self) -> str:
        with self._lock:
            path = self._last_diag_path
        return _diagnostic_tail(path)

    def wait_ready(self, timeout: float = 5.0) -> bool:
        """Wait for the current standby's bounded ready handshake (tests/ops)."""
        deadline = time.monotonic() + max(0.0, float(timeout))
        while time.monotonic() < deadline:
            with self._lock:
                standby = self._standby
                spawning = self._spawning
            if standby is None:
                if not spawning:
                    return False
            else:
                if standby.ready.is_set() and not standby.exited.is_set():
                    return True
                if standby.exited.is_set() or standby.proc.poll() is not None:
                    return False
            time.sleep(0.01)
        return False

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> bool:
        """Asynchronously create one standby. Never blocks on import."""
        with self._lock:
            if self._closing:
                return False
            if self._standby is not None or self._spawning:
                return False
            self._spawning = True
            self._spawn_count += 1
            epoch = self._epoch
            thread = threading.Thread(
                target=self._spawn_and_install,
                kwargs={"epoch": epoch, "replenish": False},
                name="motion-prewarm-spawn",
                daemon=True,
            )
            self._spawn_thread = thread
        thread.start()
        return True

    def replenish(self) -> bool:
        """Asynchronously recreate a standby after a run released admission."""
        with self._lock:
            if self._closing:
                return False
            if self._standby is not None or self._spawning:
                return False
            self._spawning = True
            self._spawn_count += 1
            epoch = self._epoch
            thread = threading.Thread(
                target=self._spawn_and_install,
                kwargs={"epoch": epoch, "replenish": True},
                name="motion-prewarm-spawn",
                daemon=True,
            )
            self._spawn_thread = thread
        thread.start()
        return True

    def close(self) -> None:
        """Close the idle standby (EOF) and reap it with a bounded grace."""
        with self._lock:
            self._closing = True
            self._epoch += 1
            standby = self._standby
            self._standby = None
            spawn_thread = self._spawn_thread if self._spawning else None
        if standby is not None:
            self._cancel(standby, wait=True)
        if spawn_thread is not None and spawn_thread.is_alive():
            spawn_thread.join(timeout=2.0)
        with self._lock:
            self._spawning = False
            self._spawn_thread = None
            # A closed pool is retired; start() creates a new default pool.

    # -- claim -------------------------------------------------------------
    def claim(
        self,
        *,
        argv: list,
        env: dict,
        cwd: str,
        log_path: str,
        run_id: str = "",
    ) -> Optional[Claim]:
        """Claim the ready standby with one job, or return ``None`` for cold.

        ``None`` is safe only because no job bytes were sent.  After the first
        write attempt every failure raises :class:`PrewarmAssignmentError`.
        """
        claimed: Optional[_Standby] = None
        cancel: Optional[_Standby] = None
        reason = ""
        with self._lock:
            standby = self._standby
            if standby is None:
                # A cold launch wins over an in-flight import. The spawning
                # thread must dispose of its child instead of installing it
                # alongside the new motion worker.
                if self._spawning:
                    self._epoch += 1
                reason = "no standby"
            else:
                frozen = self._frozen_env_diff(env)
                if frozen:
                    self._standby = None
                    cancel = standby
                    reason = "frozen env differs: " + ",".join(frozen)
                elif standby.exited.is_set() or standby.proc.poll() is not None:
                    self._standby = None
                    cancel = standby
                    reason = "standby dead"
                elif standby.assigned.is_set():
                    self._standby = None
                    cancel = standby
                    reason = "standby transport already assigned"
                elif not standby.ready.is_set():
                    self._standby = None
                    cancel = standby
                    reason = "standby still initializing"
                else:
                    self._standby = None
                    claimed = standby

        if cancel is not None:
            # Log the bounded diagnostic before the process is reaped/unlinked.
            self._log_cold(run_id, reason, cancel)
            self._cancel(cancel, wait=False)
            return None
        if claimed is None:
            self._log_cold(run_id, reason)
            return None

        payload = {
            "argv": [str(item) for item in argv],
            "env": {str(key): str(value) for key, value in dict(env).items()},
            "cwd": str(cwd),
            "log_path": str(log_path),
        }
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
        deadline = time.monotonic() + self._config.assign_timeout_s
        try:
            _write_assignment(claimed.proc.stdin, data, deadline)
        except BaseException as exc:  # noqa: BLE001 - uncertainty must propagate
            self._uncertain_teardown(claimed, f"job write failed: {type(exc).__name__}")
            raise PrewarmAssignmentError(
                f"motion prewarm assignment uncertain after write failure "
                f"({type(exc).__name__}); refusing cold fallback"
            ) from exc
        # The full line was flushed. Close the write side so the child sees the
        # end of its one and only job; close errors after a successful flush do
        # not change the assignment decision.
        try:
            claimed.proc.stdin.close()
        except Exception:
            pass

        if not claimed.assigned.wait(timeout=max(0.0, deadline - time.monotonic())):
            self._uncertain_teardown(claimed, "assignment ACK timeout")
            raise PrewarmAssignmentError(
                "motion prewarm assignment not acknowledged before the bounded "
                "deadline; refusing cold fallback"
            )

        import_ms = float(claimed.import_ms or 0.0)
        print(
            f"{_LOG_PREFIX} run {run_id}: prewarm worker used pid={claimed.proc.pid} "
            f"preimport_ms={import_ms:.1f}",
            flush=True,
        )
        self._cleanup_diag(claimed)
        return Claim(proc=claimed.proc, pid=claimed.proc.pid, import_ms=import_ms)

    # -- internals ---------------------------------------------------------
    def _frozen_env_diff(self, env: dict) -> list:
        base = self._config.base_env
        differing = []
        for key in _IMPORT_FROZEN_ENV_KEYS:
            if str(env.get(key) or "") != str(base.get(key) or ""):
                differing.append(key)
        return differing

    def _spawn_and_install(self, *, epoch: int, replenish: bool) -> None:
        try:
            if replenish and self._config.replenish_delay_s:
                deadline = time.monotonic() + self._config.replenish_delay_s
                while time.monotonic() < deadline:
                    with self._lock:
                        if self._closing or self._epoch != epoch:
                            return
                    time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
            callback = self._config.is_motion_active
            if callback is not None and replenish:
                try:
                    active = bool(callback())
                except Exception:
                    active = True  # uncertainty always wins against spawning.
                if active:
                    self._last_error = "motion active at replenish"
                    print(
                        f"{_LOG_PREFIX} replenish skipped: motion active",
                        flush=True,
                    )
                    return
            with self._lock:
                if self._closing or self._epoch != epoch:
                    return
            standby = self._spawn()
            watcher = threading.Thread(
                target=self._watch_standby,
                args=(standby,),
                name="motion-prewarm-watch",
                daemon=True,
            )
            standby.watcher = watcher
            watcher.start()
            with self._lock:
                if self._closing or self._epoch != epoch or self._standby is not None:
                    cancel = standby
                else:
                    self._standby = standby
                    cancel = None
            if cancel is not None:
                self._cancel(cancel, wait=False)
                return
        except Exception as exc:  # noqa: BLE001 - prewarm is an optimization
            self._last_error = f"spawn failed: {type(exc).__name__}: {exc}"
            print(
                f"{_LOG_PREFIX} standby spawn failed: "
                f"{type(exc).__name__}: {exc}",
                flush=True,
            )
        finally:
            with self._lock:
                self._spawning = False
                self._spawn_thread = None

    def _spawn(self) -> _Standby:
        try:
            os.makedirs(self._config.diag_dir, exist_ok=True)
        except OSError:
            pass
        ready_r, ready_w = os.pipe()
        diag_path = os.path.join(
            self._config.diag_dir,
            f"motion-prewarm-{os.getpid()}-{int(time.time() * 1000)}-"
            f"{self._spawn_count}.log",
        )
        env = dict(self._config.base_env)
        env.pop(_ENV_READY_FD, None)
        env[_ENV_READY_FD] = str(ready_w)
        env["PYTHONUNBUFFERED"] = "1"
        command = [
            self._config.python,
            "-m",
            "launch.motion_prewarm_child",
            "--entry-module",
            self._config.entry_module,
            "--entry-main",
            self._config.entry_main,
            "--parent-pid",
            str(os.getpid()),
        ]
        diag_handle = None
        proc = None
        try:
            diag_handle = open(diag_path, "wb")
            proc = subprocess.Popen(
                command,
                cwd=self._config.cwd,
                env=env,
                stdin=subprocess.PIPE,
                stdout=diag_handle,
                stderr=subprocess.STDOUT,
                pass_fds=(ready_w,),
                close_fds=True,
            )
        except BaseException:
            try:
                os.close(ready_r)
            except OSError:
                pass
            try:
                os.close(ready_w)
            except OSError:
                pass
            try:
                if diag_handle is not None:
                    diag_handle.close()
            except Exception:
                pass
            try:
                os.unlink(diag_path)
            except OSError:
                pass
            raise
        finally:
            try:
                if diag_handle is not None:
                    diag_handle.close()
            except Exception:
                pass
            try:
                os.close(ready_w)
            except OSError:
                pass
        with self._lock:
            self._last_diag_path = diag_path
        print(f"{_LOG_PREFIX} standby spawned pid={proc.pid}", flush=True)
        return _Standby(
            proc=proc,
            ready_fd=ready_r,
            diag_path=diag_path,
            entry_module=self._config.entry_module,
            entry_main=self._config.entry_main,
        )

    def _watch_standby(self, standby: _Standby) -> None:
        buffer = b""
        got_ready = False
        assigned = False
        deadline = time.monotonic() + self._config.ready_timeout_s
        try:
            while not standby.stop.is_set():
                if not got_ready and time.monotonic() >= deadline:
                    standby.error = "ready handshake timed out"
                    self._last_error = standby.error
                    _terminate_bounded(standby.proc, grace_s=0.5)
                    break
                timeout = 0.2
                if not got_ready:
                    timeout = min(timeout, max(0.0, deadline - time.monotonic()))
                try:
                    readable, _, _ = select.select([standby.ready_fd], [], [], timeout)
                except (OSError, ValueError):
                    break
                if not readable:
                    if standby.proc.poll() is not None:
                        break
                    continue
                try:
                    chunk = os.read(standby.ready_fd, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                buffer += chunk
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    line = line.strip()
                    if line.startswith(b"READY"):
                        parts = line.split()
                        try:
                            standby.import_ms = float(parts[1])
                        except (IndexError, ValueError):
                            standby.import_ms = 0.0
                        got_ready = True
                        standby.ready.set()
                        print(
                            f"{_LOG_PREFIX} standby ready pid={standby.proc.pid} "
                            f"preimport_ms={standby.import_ms:.1f}",
                            flush=True,
                        )
                    elif line == b"ASSIGNED":
                        assigned = True
                        standby.assigned.set()
                        break
                if assigned:
                    return
            if not assigned:
                if got_ready:
                    standby.error = standby.error or "exited after ready before assignment"
                else:
                    standby.error = standby.error or "exited before ready"
                self._last_error = standby.error
                try:
                    standby.proc.wait(timeout=0.2)
                except Exception:
                    pass
                tail = _diagnostic_tail(standby.diag_path)
                if tail:
                    print(
                        f"{_LOG_PREFIX} standby pid={standby.proc.pid} "
                        f"{standby.error}; diagnostic tail: {tail}",
                        flush=True,
                    )
                standby.exited.set()
        finally:
            if not assigned:
                # Reap even when TERM was ignored during native imports. This
                # runs on the existing watcher, not on the motion launch path.
                _terminate_bounded(standby.proc, grace_s=0.2)
                self._cleanup_diag(standby)
            try:
                os.close(standby.ready_fd)
            except OSError:
                pass
            if not assigned:
                standby.exited.set()

    def _cancel(self, standby: _Standby, *, wait: bool, grace_s: float = 1.0) -> None:
        standby.stop.set()
        _safe_close_stdin(standby.proc)
        if wait:
            _terminate_bounded(standby.proc, grace_s=grace_s)
        else:
            if standby.proc.poll() is None:
                try:
                    standby.proc.terminate()
                except (ProcessLookupError, OSError):
                    pass
        watcher = standby.watcher
        if wait and watcher is not None and watcher.is_alive() and watcher is not threading.current_thread():
            watcher.join(timeout=max(0.05, grace_s))
        if wait or standby.proc.poll() is not None:
            self._cleanup_diag(standby)

    def _uncertain_teardown(self, standby: _Standby, reason: str) -> None:
        print(
            f"{_LOG_PREFIX} assignment uncertain pid={standby.proc.pid} "
            f"({reason}); terminating candidate, no cold fallback",
            flush=True,
        )
        standby.stop.set()
        _safe_close_stdin(standby.proc)
        _terminate_bounded(standby.proc, grace_s=2.0)
        watcher = standby.watcher
        if watcher is not None and watcher.is_alive() and watcher is not threading.current_thread():
            watcher.join(timeout=1.0)
        self._last_error = reason
        self._cleanup_diag(standby)

    def _log_cold(self, run_id: str, reason: str, standby: Optional[_Standby] = None) -> None:
        detail = ""
        if standby is not None:
            try:
                detail = f" pid={standby.proc.pid} rc={standby.proc.poll()}"
            except Exception:
                detail = ""
            tail = _diagnostic_tail(standby.diag_path)
            if tail:
                detail += f" diagnostic={tail}"
        print(
            f"{_LOG_PREFIX} run {run_id}: cold launch ({reason}{detail})",
            flush=True,
        )

    def _cleanup_diag(self, standby: _Standby) -> None:
        try:
            os.unlink(standby.diag_path)
        except OSError:
            pass


# -- process-wide default pool (used by the production runtime) ------------
_default_lock = threading.Lock()
_default_pool: Optional[Pool] = None
_atexit_registered = False


def _register_atexit() -> None:
    global _atexit_registered
    with _default_lock:
        if _atexit_registered:
            return
        _atexit_registered = True
    atexit.register(stop)


def start(
    *,
    python: str,
    cwd: str,
    base_env: dict,
    diag_dir: str,
    entry_module: str = "motion_loop",
    entry_main: str = "main",
    is_motion_active: Optional[Callable[[], bool]] = None,
) -> bool:
    """Start the production standby once (asynchronously). Import has no effect."""
    global _default_pool
    if not _env_enabled():
        print(f"{_LOG_PREFIX} disabled by {_ENV_ENABLE}", flush=True)
        return False
    _register_atexit()
    with _default_lock:
        if _default_pool is None:
            _default_pool = Pool(
                python=python,
                cwd=cwd,
                base_env=base_env,
                diag_dir=diag_dir,
                entry_module=entry_module,
                entry_main=entry_main,
                is_motion_active=is_motion_active,
            )
        pool = _default_pool
    return pool.start()


def claim(
    *,
    argv: list,
    env: dict,
    cwd: str,
    log_path: str,
    run_id: str = "",
) -> Optional[Claim]:
    """Claim the production standby; ``None`` means a safe cold launch."""
    with _default_lock:
        pool = _default_pool
    if pool is None:
        print(
            f"{_LOG_PREFIX} run {run_id}: cold launch "
            f"({'disabled' if not _env_enabled() else 'not started'})",
            flush=True,
        )
        return None
    return pool.claim(argv=argv, env=env, cwd=cwd, log_path=log_path, run_id=run_id)


def replenish() -> bool:
    """Recreate the standby after run admission was released (best effort)."""
    with _default_lock:
        pool = _default_pool
    if pool is None or not _env_enabled():
        return False
    return pool.replenish()


def stop() -> None:
    """Stop/reap the idle standby. A claimed worker is owned by its run lifecycle."""
    global _default_pool
    with _default_lock:
        pool, _default_pool = _default_pool, None
    if pool is not None:
        pool.close()


def is_started() -> bool:
    with _default_lock:
        pool = _default_pool
    if pool is None:
        return False
    snapshot = pool.snapshot()
    return bool(snapshot["pid"] or snapshot["spawning"])


def last_diagnostic_tail() -> str:
    with _default_lock:
        pool = _default_pool
    return pool.last_diagnostic_tail() if pool is not None else ""
