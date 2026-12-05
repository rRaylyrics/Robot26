"""Lifecycle and subprocess boundary for opt-in shadow watchers.

The HTTP endpoint only reads the snapshot produced here.  Sampling runs on one
daemon thread, one low-frequency fresh read at a time, and every evaluator is a
bounded child process fed a small allow-listed JSON document on stdin.  The
platform never hands a device handle to a plugin and never accepts a verdict,
run id, timestamp or source from the child.
"""
from __future__ import annotations

import errno
import json
import math
import os
import selectors
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .profile import (
    LoadedProfile,
    ShadowPluginSpec,
    load_profile,
    sanitize_message,
)

SOURCE = "system0:state"
INPUT_SCHEMA = 1
OUTPUT_SCHEMA = 1
MAX_OUTPUT_BYTES = 64 * 1024
MAX_STDERR_BYTES = 4 * 1024
# stdin is the small, platform-built allow-listed document.  The write is
# non-blocking and shares the child's monotonic deadline (see
# _communicate_bounded), so a full pipe -- for example a child that never reads
# stdin -- can only end in that deadline, never in an unbounded write.
MAX_INPUT_BYTES = 16 * 1024
MAX_SUMMARY_CHARS = 500
_IO_CHUNK_BYTES = 8192
DEFAULT_MAX_STATE_AGE_MS = 3000
# macOS must not use subprocess.Popen for evaluators while the host has live
# gRPC threads: Popen's fork-before-exec path is what crashed on 5006
# (`crashed on child side of fork pre-exec` / libdispatch recursive lock).
# os.posix_spawn is the platform spawn primitive and does not run Python's
# fork/exec child path.  It has no cwd argument, so this trusted, constant
# bootstrap is exec'd first: it chdirs into the plugin package, closes every
# inherited fd above stderr, and execs the evaluator with the same -I -B and
# minimal environment.  The evaluator itself is never run through a shell.
_MACOS_EVALUATOR_BOOTSTRAP = r"""
import os
import sys

_cwd = sys.argv[1]
_entry = sys.argv[2]
try:
    os.chdir(_cwd)
except OSError:
    os._exit(127)

try:
    _names = os.listdir("/dev/fd")
except OSError:
    try:
        _limit = int(os.sysconf("SC_OPEN_MAX"))
    except (OSError, ValueError):
        _limit = 1024
    os.closerange(3, _limit)
else:
    for _name in _names:
        try:
            _fd = int(_name)
        except (TypeError, ValueError):
            continue
        if _fd <= 2:
            continue
        try:
            os.close(_fd)
        except OSError:
            pass

try:
    os.execve(
        sys.executable,
        [sys.executable, "-I", "-B", _entry],
        os.environ,
    )
except OSError:
    os._exit(127)
"""
_MACOS_SPAWN_POLL_S = 0.005
# Only these fields cross into the untrusted child.  Device clients, addresses,
# credentials, raw messages and action channels never do.
STATE_KEYS = (
    "timestamp_unix_ms", "backend", "busy",
    "left_joints", "right_joints", "left_pose", "right_pose",
)


class _PosixSpawnProcess:
    """Small Popen-compatible handle for an ``os.posix_spawn`` child.

    The bounded I/O path only needs pid/stdin/stdout/stderr, ``wait(timeout)``,
    ``poll()`` and ``kill()``.  Keeping the surface small avoids re-entering
    subprocess machinery (and its fork-before-exec path) on macOS.
    """

    def __init__(self, pid, stdin, stdout, stderr):
        self.pid = pid
        self.stdin = stdin
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = None
        self._wait_lock = threading.Lock()

    def _poll_locked(self):
        if self.returncode is not None:
            return self.returncode
        try:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
        except ChildProcessError:
            # Some other reaper took the child, so its real status is gone.
            # Keep a failure marker (never a success-looking 0); _kill only
            # reads "returncode is set" as "already reaped" and then refuses
            # to send a signal to a possibly reused pid.
            self.returncode = -signal.SIGKILL
            return self.returncode
        if pid == 0:
            return None
        if os.WIFEXITED(status):
            self.returncode = os.WEXITSTATUS(status)
        elif os.WIFSIGNALED(status):
            self.returncode = -os.WTERMSIG(status)
        else:
            self.returncode = status
        return self.returncode

    def poll(self):
        with self._wait_lock:
            return self._poll_locked()

    def wait(self, timeout=None):
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            returncode = self.poll()
            if returncode is not None:
                return returncode
            if deadline is not None and time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(self.pid, timeout)
            time.sleep(_MACOS_SPAWN_POLL_S)

    def kill(self):
        try:
            os.kill(self.pid, signal.SIGKILL)
        except OSError:
            pass


@dataclass
class _PluginState:
    spec: ShadowPluginSpec
    status: str = "idle"
    evidence: dict | None = None
    error: str | None = None


@dataclass
class ShadowWatcherService:
    sample: object
    env: dict | None = None
    plugin_root: Path | None = None
    now_ms: object = None
    max_state_age_ms: int = DEFAULT_MAX_STATE_AGE_MS
    profile: LoadedProfile | None = None
    _states: list[_PluginState] = field(default_factory=list)
    _profile_error: str | None = None
    _interval_s: float = 10.0
    _lock: threading.RLock = field(default_factory=threading.RLock)
    _stop: threading.Event = field(default_factory=threading.Event)
    _thread: threading.Thread | None = None
    _generation: int = 0
    _running_proc: object | None = None

    def __post_init__(self):
        self.now_ms = self.now_ms or (lambda: int(time.time() * 1000))
        profile = self.profile or load_profile(self.env, plugin_root=self.plugin_root)
        self.profile = profile
        self._interval_s = float(profile.sample_interval_s)
        self._profile_error = profile.profile_error
        self._states = [_PluginState(spec=spec) for spec in profile.plugins]

    @property
    def enabled(self) -> bool:
        return bool(self.profile and self.profile.enabled)

    @property
    def started(self) -> bool:
        thread = self._thread
        return (thread is not None and thread.is_alive()
                and not self._stop.is_set())

    def _reset_states_locked(self) -> None:
        for item in self._states:
            item.status = "idle"
            item.evidence = None
            item.error = None

    def start(self) -> bool:
        """Start one sampling thread; disabled profiles start nothing.

        A previous round that has not fully exited is never duplicated: start
        refuses until that thread is gone, and the generation guard discards any
        late writes from it.
        """
        with self._lock:
            if not self.enabled or not self._states:
                return False
            thread = self._thread
            if thread is not None and thread.is_alive():
                return False
            self._stop.clear()
            self._generation += 1
            generation = self._generation
            self._reset_states_locked()
            self._thread = threading.Thread(
                target=self._loop, args=(generation,),
                name="shadow-watchers", daemon=True)
            self._thread.start()
            return True

    def stop(self, timeout_s: float = 1.0) -> None:
        """Stop sampling, cancel the in-flight child and clear the snapshot.

        Bounded join: if a stuck child keeps the old thread alive past the
        timeout we leave it referenced (start therefore cannot duplicate it) and
        the generation guard prevents it from publishing into a later round.
        """
        with self._lock:
            self._generation += 1
            self._stop.set()
            proc = self._running_proc
            self._running_proc = None
            self._reset_states_locked()
        if proc is not None:
            self._kill(proc)
            self._reap(proc)
        thread = self._thread
        if (thread is not None and thread.is_alive()
                and thread is not threading.current_thread()):
            thread.join(timeout=max(0.0, timeout_s))
        with self._lock:
            if self._thread is not None and not self._thread.is_alive():
                self._thread = None

    def _loop(self, generation: int) -> None:
        while not self._stop.is_set() and generation == self._generation:
            try:
                self._sample_once(generation)
            except Exception:  # noqa: BLE001 - one bad cycle must not kill the loop
                self._mark_all("error", "shadow watcher sampler failure",
                               generation)
            if self._stop.wait(self._interval_s):
                break

    def _mark_all(self, status: str, error: str | None,
                  generation: int | None = None) -> None:
        with self._lock:
            if (generation is not None
                    and generation != self._generation):
                return
            if self._stop.is_set():
                return
            for item in self._states:
                item.status = status
                item.evidence = None
                item.error = sanitize_message(error) if error else None

    def _sample_once(self, generation: int | None = None) -> None:
        """Take exactly one fresh sample and run every selected evaluator."""
        if generation is None:
            generation = self._generation
        if generation != self._generation or self._stop.is_set():
            return
        try:
            raw = self.sample() if callable(self.sample) else None
        except Exception as exc:  # noqa: BLE001 - host read failure is unavailable
            self._mark_all("unavailable", f"System0 read failed: {type(exc).__name__}",
                           generation)
            return
        sample, reason = self._validated_sample(raw)
        if sample is None:
            self._mark_all("unavailable", reason, generation)
            return
        for item in self._states:
            if generation != self._generation or self._stop.is_set():
                return
            summary, error = self._evaluate(item.spec, sample, generation)
            with self._lock:
                if generation != self._generation or self._stop.is_set():
                    return
                if error is not None:
                    item.status = "error"
                    item.evidence = None
                    item.error = sanitize_message(error)
                else:
                    item.status = "running"
                    item.error = None
                    item.evidence = {
                        "observed_at_ms": sample["observed_at_ms"],
                        "run_id": sample["run_id"],
                        "source": sample["source"],
                        "summary": summary,
                    }

    def _validated_sample(self, raw):
        if not isinstance(raw, dict):
            return None, "no fresh System0 state"
        observed = raw.get("observed_at_ms")
        if type(observed) not in (int, float) or not math.isfinite(float(observed)) or observed <= 0:
            return None, "System0 sample has no observation time"
        source = str(raw.get("source") or "")
        if source != SOURCE:
            return None, "System0 sample has an untrusted source"
        state = raw.get("state")
        if not isinstance(state, dict):
            return None, "System0 sample has no state"
        state_ts = state.get("timestamp_unix_ms")
        if type(state_ts) not in (int, float) or not math.isfinite(float(state_ts)) or state_ts <= 0:
            return None, "System0 state has no timestamp"
        age = int(self.now_ms()) - int(state_ts)
        if age < -1000 or age > self.max_state_age_ms:
            return None, f"System0 state is not fresh ({age} ms)"
        run_id = raw.get("run_id")
        if run_id is not None:
            run_id = sanitize_message(run_id, limit=128) or None
        filtered = {}
        for key in STATE_KEYS:
            value = state.get(key)
            if key == "busy":
                filtered[key] = bool(value)
            elif key == "backend":
                filtered[key] = sanitize_message(value, limit=64)
            else:
                try:
                    filtered[key] = int(value or 0)
                except (TypeError, ValueError):
                    return None, f"System0 state field {key} is invalid"
        return {
            "observed_at_ms": int(observed),
            "run_id": run_id,
            "source": SOURCE,
            "state": filtered,
        }, None

    def _evaluate(self, spec: ShadowPluginSpec, sample: dict,
                  generation: int | None = None):
        argv = [sys.executable, "-I", "-B", str(spec.entry)]
        child_env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "PYTHONIOENCODING": "utf-8",
            "LANG": "C.UTF-8",
        }
        payload = {
            "schema": INPUT_SCHEMA,
            "watcher_id": spec.id,
            "observed_at_ms": sample["observed_at_ms"],
            "run_id": sample["run_id"],
            "source": sample["source"],
            "state": dict(sample["state"]),
        }
        try:
            payload_bytes = json.dumps(
                payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        except (TypeError, ValueError) as exc:
            return None, f"evaluator input is not encodable: {type(exc).__name__}"
        if len(payload_bytes) > MAX_INPUT_BYTES:
            return None, "evaluator input is too large"
        try:
            if sys.platform == "darwin":
                proc = self._spawn_macos(argv, spec.package, child_env)
            else:
                popen_kwargs = {}
                if os.name == "posix":
                    popen_kwargs["start_new_session"] = True
                proc = subprocess.Popen(
                    argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, text=False, cwd=str(spec.package),
                    env=child_env, **popen_kwargs)
        except Exception as exc:  # noqa: BLE001 - evaluator launch is isolated
            return None, self._launch_error_message(exc)
        with self._lock:
            stale = (generation is not None
                     and (generation != self._generation or self._stop.is_set()))
            if not stale:
                self._running_proc = proc
        if stale:
            self._kill(proc)
            self._reap(proc)
            self._close_streams(proc)
            return None, "shadow watcher stopped"
        try:
            return self._communicate_bounded(proc, payload_bytes, spec.timeout_ms)
        except Exception as exc:  # noqa: BLE001 - one plugin's I/O is isolated
            self._kill(proc)
            self._reap(proc)
            self._close_streams(proc)
            return None, f"evaluator io failed: {type(exc).__name__}"
        finally:
            with self._lock:
                if self._running_proc is proc:
                    self._running_proc = None

    @staticmethod
    def _launch_error_message(exc) -> str:
        """Name a spawn failure without echoing a host path or child stderr."""
        if isinstance(exc, OSError) and exc.errno:
            code = errno.errorcode.get(exc.errno) or f"errno {exc.errno}"
            return f"evaluator launch failed: {type(exc).__name__}/{code}"
        return f"evaluator launch failed: {type(exc).__name__}"

    @staticmethod
    def _spawn_macos(argv, cwd: Path, env: dict):
        """Spawn the evaluator with ``os.posix_spawn``, never Python's fork.

        ``os.posix_spawn`` supplies the process/session and pipe file actions
        but has no ``cwd`` parameter.  A trusted constant bootstrap therefore
        chdirs to the plugin package, closes inherited descriptors above
        stderr, and execs the real evaluator with the already-built argv.
        """
        entry = str(argv[-1])
        stdin_r, stdin_w = os.pipe()
        stdout_r, stdout_w = os.pipe()
        stderr_r, stderr_w = os.pipe()
        child_ends = (stdin_r, stdout_w, stderr_w)
        parent_ends = (stdin_w, stdout_r, stderr_r)
        all_ends = (stdin_r, stdin_w, stdout_r, stdout_w, stderr_r, stderr_w)
        actions = [
            (os.POSIX_SPAWN_DUP2, stdin_r, 0),
            (os.POSIX_SPAWN_DUP2, stdout_w, 1),
            (os.POSIX_SPAWN_DUP2, stderr_w, 2),
        ]
        # The bootstrap also closes every other inherited fd.  Closing the
        # pipe ends here keeps the spawned process from carrying duplicates
        # even before the bootstrap runs.
        for fd in sorted(set(all_ends) - {0, 1, 2}):
            actions.append((os.POSIX_SPAWN_CLOSE, fd))
        try:
            pid = os.posix_spawn(
                sys.executable,
                [sys.executable, "-I", "-B", "-c",
                 _MACOS_EVALUATOR_BOOTSTRAP, str(cwd), entry],
                env,
                file_actions=actions,
                setsid=True,
            )
        except BaseException:
            for fd in all_ends:
                try:
                    os.close(fd)
                except OSError:
                    pass
            raise
        for fd in child_ends:
            try:
                os.close(fd)
            except OSError:
                pass
        streams = []
        remaining = list(parent_ends)
        try:
            # Keep stdin buffered like Popen's pipe writer: FileIO.write on a
            # large, blocking pipe write can return a short count.  stdout and
            # stderr are read directly from their descriptors below.
            for fd, mode, buffering in ((stdin_w, "wb", -1),
                                        (stdout_r, "rb", 0),
                                        (stderr_r, "rb", 0)):
                streams.append(os.fdopen(fd, mode, buffering=buffering))
                remaining.remove(fd)
        except BaseException:
            for stream in streams:
                try:
                    stream.close()
                except OSError:
                    pass
            for fd in remaining:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                os.waitpid(pid, 0)
            except OSError:
                pass
            raise
        return _PosixSpawnProcess(pid, *streams)

    def _communicate_bounded(self, proc, payload: bytes, timeout_ms: int):
        """Drain stdout/stderr in parallel under one shared monotonic deadline.

        Never call ``communicate`` here: it buffers arbitrary child output in
        memory and only checks the size afterwards.  Every chunk is bounded and
        any overflow or timeout kills the whole process group before reaping.
        """
        timeout_s = timeout_ms / 1000.0
        deadline = time.monotonic() + timeout_s
        stdin_error = None
        stdin = proc.stdin
        stdin_fd = None
        if stdin is not None:
            try:
                stdin_fd = stdin.fileno()
                os.set_blocking(stdin_fd, False)
            except (BrokenPipeError, OSError, ValueError) as exc:
                # The child may already be gone (crash/exec failure) or this
                # process's pipe may have been invalidated.  Keep draining
                # instead of killing at once, so the visible error can name the
                # exception, errno and child exit status instead of collapsing
                # every cause into the same "input failed" string.
                stdin_error = exc
                stdin_fd = None
                try:
                    stdin.close()
                except OSError:
                    pass
        stdout = proc.stdout
        stderr = proc.stderr
        stdout_fd = stdout.fileno() if stdout is not None else None
        stderr_fd = stderr.fileno() if stderr is not None else None
        if stdout_fd is None or stderr_fd is None:
            self._kill(proc)
            self._reap(proc)
            self._close_streams(proc)
            return None, "evaluator pipes are unavailable"
        out = bytearray()
        err = bytearray()
        stdin_view = memoryview(payload)
        stdin_open = stdin_fd is not None and len(stdin_view) > 0
        selector = selectors.DefaultSelector()
        streams = {stdout_fd: stdout, stderr_fd: stderr}
        try:
            if stdin_fd is not None:
                if stdin_open:
                    selector.register(stdin_fd, selectors.EVENT_WRITE)
                else:
                    try:
                        stdin.close()
                    except OSError as exc:
                        if stdin_error is None:
                            stdin_error = exc
            selector.register(stdout_fd, selectors.EVENT_READ)
            selector.register(stderr_fd, selectors.EVENT_READ)
            # stdin is written non-blockingly in this same loop.  A child that
            # never reads it can therefore leave the pipe full, but the shared
            # deadline still kills and reaps it; the write can never outlive
            # the evaluator timeout or stall the sampling thread past `stop`.
            while streams or stdin_open:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._kill(proc)
                    self._reap(proc)
                    return None, f"evaluator timeout after {timeout_ms} ms"
                for key, mask in selector.select(remaining):
                    fd = key.fd
                    if stdin_open and fd == stdin_fd:
                        if not mask & selectors.EVENT_WRITE:
                            continue
                        try:
                            written = os.write(fd, stdin_view[:_IO_CHUNK_BYTES])
                        except (BlockingIOError, InterruptedError):
                            continue
                        except (BrokenPipeError, OSError, ValueError) as exc:
                            stdin_error = exc
                            written = len(stdin_view)
                        if written <= 0:
                            if stdin_error is None:
                                stdin_error = BrokenPipeError(
                                    errno.EPIPE, "stdin write made no progress")
                            stdin_view = stdin_view[len(stdin_view):]
                            stdin_open = False
                            selector.unregister(fd)
                            try:
                                stdin.close()
                            except OSError:
                                pass
                            continue
                        stdin_view = stdin_view[written:]
                        if not len(stdin_view):
                            stdin_open = False
                            selector.unregister(fd)
                            try:
                                stdin.close()
                            except (BrokenPipeError, OSError, ValueError) as exc:
                                if stdin_error is None:
                                    stdin_error = exc
                        continue
                    stream = streams.get(fd)
                    if stream is None:
                        continue
                    try:
                        chunk = os.read(fd, _IO_CHUNK_BYTES)
                    except OSError:
                        chunk = b""
                    if not chunk:
                        selector.unregister(fd)
                        del streams[fd]
                        try:
                            stream.close()
                        except OSError:
                            pass
                        continue
                    if fd == stdout_fd:
                        out.extend(chunk)
                        if len(out) > MAX_OUTPUT_BYTES:
                            self._kill(proc)
                            self._reap(proc)
                            return None, "evaluator output is too large"
                    else:
                        err.extend(chunk)
                        if len(err) > MAX_STDERR_BYTES:
                            self._kill(proc)
                            self._reap(proc)
                            return None, "evaluator stderr is too large"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._kill(proc)
                self._reap(proc)
                return None, f"evaluator timeout after {timeout_ms} ms"
            try:
                returncode = proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                self._kill(proc)
                self._reap(proc)
                return None, f"evaluator timeout after {timeout_ms} ms"
        finally:
            selector.close()
            self._close_streams(proc)
        if stdin_error is not None:
            return None, self._stdin_error_message(stdin_error, returncode)
        if returncode:
            # Never echo child stderr: it may contain host paths or secrets.
            return None, f"evaluator exited {returncode}"
        try:
            text = out.decode("utf-8")
        except UnicodeDecodeError:
            return None, "evaluator output is not valid UTF-8"
        try:
            result = json.loads(text)
        except ValueError:
            return None, "evaluator output is not JSON"
        if not isinstance(result, dict):
            return None, "evaluator output must be an object"
        if type(result.get("schema")) is not int or result.get("schema") != OUTPUT_SCHEMA:
            return None, "evaluator output schema is incompatible"
        if result.get("ok") is not True:
            return None, str(result.get("error") or "evaluator reported failure")
        summary = str(result.get("summary") or "").strip()
        if not summary:
            return None, "evaluator output has no summary"
        return sanitize_message(summary, limit=MAX_SUMMARY_CHARS), None

    @staticmethod
    def _stdin_error_message(exc, returncode) -> str:
        """Name the stdin failure without ever turning it into a success.

        The old single message hid whether the child had already exited (EPIPE
        from an exec/startup crash), whether this process's fd was invalid
        (EBADF, e.g. an fd-reuse race) or whether the stream object was already
        closed.  Keep the stable prefix for the UI, append the cause, and add
        the child's exit status when it is known.
        """
        if isinstance(exc, BrokenPipeError):
            detail = (
                "stdin closed before the evaluator read it "
                "(BrokenPipeError/EPIPE)")
        elif isinstance(exc, ValueError):
            detail = "stdin was already closed in this process (ValueError)"
        elif isinstance(exc, OSError):
            name = errno.errorcode.get(exc.errno) if exc.errno else None
            detail = (
                "stdin was unusable "
                f"({type(exc).__name__}/{name or 'unknown errno'})")
        else:
            detail = f"stdin write failed ({type(exc).__name__})"
        message = f"evaluator input failed: {detail}"
        if returncode is not None:
            message += f"; child exited {returncode}"
        return message

    @classmethod
    def _close_streams(cls, proc) -> None:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is None:
                continue
            try:
                stream.close()
            except OSError:
                pass

    @classmethod
    def _reap(cls, proc) -> None:
        """Reap a killed/late child without closing pipes owned by a reader.

        Closing a registered pipe from another thread does not reliably wake
        ``select`` on every platform; the sampling thread therefore owns pipe
        close, and stop only kills and waits here.
        """
        try:
            proc.wait(timeout=1.0)
        except Exception:  # noqa: BLE001 - final best-effort reap
            cls._kill(proc)
            try:
                proc.wait(timeout=1.0)
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _proc_wait_lock(proc):
        """Return the lock that serialises this handle's waitpid/reap state."""
        lock = getattr(proc, "_wait_lock", None)
        if lock is None:
            lock = getattr(proc, "_waitpid_lock", None)
        return lock

    @classmethod
    def _kill(cls, proc) -> None:
        if os.name == "posix":
            # ``returncode`` stays None until *this* process has reaped the
            # leader; a zombie leader still reads None.  Reading it under the
            # same lock as poll()/wait() closes the stop() gap where the
            # sampling thread reaps between stop taking the proc reference and
            # the group kill.  Once reaped, the pid may be reused as an
            # unrelated group leader, so killpg must be skipped.  os.waitid
            # with WNOWAIT would be the direct probe, but macOS CPython does
            # not expose os.waitid (verified on 3.9 and 3.12), so the wait
            # lock plus the returncode flag is the portable serialisation.
            lock = cls._proc_wait_lock(proc)
            if lock is None:
                cls._kill_unreaped(proc)
                return
            with lock:
                cls._kill_unreaped(proc)
            return
        try:
            proc.kill()
        except OSError:
            pass

    @staticmethod
    def _kill_unreaped(proc) -> None:
        if getattr(proc, "returncode", None) is not None:
            return
        # Popen(start_new_session=True) makes the evaluator its own
        # process-group leader, so proc.pid is the PGID.  Resolve it from
        # the live group instead of getpgid(proc.pid): once the leader
        # exits, a grandchild can still hold the pipes while getpgid
        # fails, and the old fallback then leaked that group.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            return
        except OSError:
            pass
        try:
            pgid = os.getpgid(proc.pid)
        except OSError:
            pgid = None
        if pgid is not None:
            try:
                os.killpg(pgid, signal.SIGKILL)
                return
            except OSError:
                pass
        try:
            proc.kill()
        except OSError:
            pass

    def payload(self) -> dict:
        """Non-blocking read of the last completed cycle."""
        with self._lock:
            plugins = []
            for item in self._states:
                entry = {
                    "id": item.spec.id,
                    "label": item.spec.label,
                    "version": item.spec.version,
                    "status": item.status,
                    "latest_evidence": dict(item.evidence) if item.evidence else None,
                }
                if item.error:
                    entry["error"] = sanitize_message(item.error)
                plugins.append(entry)
            out = {"ok": True, "plugins": plugins}
            if self._profile_error:
                out["profile_error"] = sanitize_message(self._profile_error)
            return out
