"""Laptop-side manager for one foreground official Client per session."""
import json
import math
import os
from pathlib import Path
import re
import shlex
import threading
import time
import uuid
from urllib.parse import urlsplit

import paramiko

REMOTE = Path(__file__).with_name("client_supervisor.py")
EMBODIMENT = "teletwin_desktop/gripper-g"
DEFAULT_URL = "wss://maas-api.x2robot.com/v1/vla/wallx"
FINAL = {"EXITED", "FAILED", "CANCELLED"}


ENV_FILE = Path(__file__).resolve().parents[1] / ".env"


def wallx_api_key():
    """Read only the project Wall-X key, without importing other secrets."""
    try:
        lines = ENV_FILE.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        lines = []
    for line in lines:
        name, sep, value = line.partition("=")
        if sep and name.strip() == "WALLX_API_KEY":
            key = value.partition(" #")[0].strip()
            if len(key) >= 2 and key[0] in ("'", '"') and key[-1] == key[0]:
                key = key[1:-1].strip()
            if key:
                return key
    key = os.getenv("WALLX_API_KEY", "").strip()
    if not key:
        raise ValueError("Missing WALLX_API_KEY in project .env or environment")
    return key


def launch_command(container):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", container):
        raise ValueError("Invalid EX001_CONTAINER")
    # Only static code goes into the SSH command. Credentials travel over stdin.
    return shlex.join(["docker", "exec", "-i", container, "bash", "-lc",
                       "source /opt/xr/bot/setup.bash >/dev/null && exec python3 -u -c "
                       + shlex.quote(REMOTE.read_text(encoding="utf-8"))])


def connect(command=launch_command):
    ssh = paramiko.SSHClient()
    ssh.load_system_host_keys(str(Path.home() / ".ssh" / "known_hosts"))
    try:
        ssh.connect(os.environ["EX001_SSH_HOST"], username=os.getenv("EX001_SSH_USER", "xr"),
                    password=os.environ["EX001_SSH_PASSWORD"], look_for_keys=False,
                    allow_agent=False, timeout=5, banner_timeout=5, auth_timeout=5)
        channel = ssh.get_transport().open_session(timeout=5)
        channel.settimeout(3)
        container = os.getenv("EX001_CONTAINER", "ex001_client-robot_client-1")
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", container):
            raise ValueError("Invalid EX001_CONTAINER")
        channel.exec_command(command(container))
        return ssh, channel
    except Exception:
        ssh.close()
        raise


class Manager:
    def __init__(self, connector=connect, log_event=None):
        self.connector = connector
        self.log_event = log_event
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.info = {"state": "IDLE"}
        self.started = None

    def status(self):
        with self.lock:
            result = self.info.copy()
            if self.started is not None:
                result.setdefault("elapsed_s", round(time.monotonic() - self.started, 2))
            return result

    def busy(self):
        with self.lock:
            return self.info["state"] not in FINAL | {"IDLE"}

    def start(self, instruction, mode, duration, preflight):
        instruction = instruction.strip()
        if (not instruction or len(instruction) > 512 or not instruction.isprintable()
                or instruction.startswith("-")):
            raise ValueError("Expected one printable instruction (1-512 characters)")
        if mode not in ("sync", "rtc") or not math.isfinite(duration) or not 0 < duration <= 480:
            raise ValueError("Expected sync/rtc and 0 < max_duration_s <= 480")
        for name in ("EX001_SSH_HOST", "EX001_SSH_PASSWORD"):
            if not os.getenv(name, "").strip():
                raise ValueError("Missing " + name)
        endpoint = os.getenv("WALLX_ENDPOINT", DEFAULT_URL)
        url = urlsplit(endpoint)
        if url.scheme != "wss" or not url.hostname or url.username or url.password:
            raise ValueError("Expected a wss:// endpoint without credentials")
        session_id = uuid.uuid4().hex
        trace_port = os.getenv("EX001_WALLX_TRACE_PORT")
        if trace_port is not None:
            if not trace_port.isascii() or not trace_port.isdecimal() or not 1 <= int(trace_port) <= 65535:
                raise ValueError("EX001_WALLX_TRACE_PORT must be a TCP port")
            endpoint = f"ws://127.0.0.1:{int(trace_port)}/runs/{session_id}"
        config = dict(session_id=session_id, instruction=instruction, mode=mode, duration=duration,
                      endpoint=endpoint, key=wallx_api_key() if trace_port is None else "trace-relay",
                      embodiment=EMBODIMENT)
        payload = json.dumps(config).encode() + b"\n"
        if len(payload) > 32000:
            raise ValueError("Configuration too large")
        with self.lock:
            if self.busy():
                raise RuntimeError("Previous VLA session still active or unconfirmed")
            self.started = time.monotonic()
            self.stop_event.clear()
            self.info = dict(session_id=session_id, instruction=instruction, mode=mode,
                             state="STARTING", max_duration_s=duration, motion_stopped=None,
                             embodiment=config["embodiment"], trace_enabled=trace_port is not None)
            self._log_state()
            threading.Thread(target=self._run, args=(payload, preflight), daemon=True).start()
            return self.status()

    def stop(self, session_id):
        with self.lock:
            if not session_id or self.info.get("session_id") != session_id:
                raise ValueError("Unknown or stale session_id")
            if self.busy():
                self.stop_event.set()
                if self.info["state"] not in ("UNCONFIRMED", "STOPPING"):
                    self.info.update(state="STOPPING", reason="stop_requested")
                    self._log_state()
            return self.status()

    def _update(self, state, **fields):
        with self.lock:
            if state in FINAL:
                fields["elapsed_s"] = round(time.monotonic() - self.started, 2)
            if state == "RUNNING" and self.stop_event.is_set():
                state = "STOPPING"
            self.info.update(state=state, **fields)
            self._log_state()

    def _log_state(self):
        if self.log_event is not None:
            self.log_event("vla_state", status=self.status())

    def _run(self, payload, preflight):
        ssh = None
        submitted = False
        try:
            if preflight():
                self._update("FAILED", reason="sdk_control_active")
                return
            if self.stop_event.is_set():
                self._update("CANCELLED")
                return
            if time.monotonic() - self.started > 15:
                raise TimeoutError()
            ssh, channel = self.connector()
            buffer = b""
            sent_stop = False
            heartbeat = time.monotonic()
            deadline = heartbeat + 10
            while True:
                now = time.monotonic()
                if not submitted and self.stop_event.is_set():
                    self._update("CANCELLED")
                    return
                if now > deadline:
                    raise TimeoutError()
                if submitted and not sent_stop:
                    if self.stop_event.is_set():
                        channel.sendall(b"S")
                        sent_stop = True
                        deadline = now + 8
                    elif now - heartbeat >= 0.5:
                        channel.sendall(b"H")
                        heartbeat = now
                if channel.recv_stderr_ready():
                    channel.recv_stderr(4096)  # Never expose remote stderr or argv.
                if not channel.recv_ready():
                    if channel.closed or channel.exit_status_ready():
                        raise EOFError()
                    time.sleep(0.025)
                    continue
                buffer += channel.recv(4096)
                if len(buffer) > 8192:
                    raise ValueError()
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    event = json.loads(line)
                    state = event["state"]
                    if state == "READY" and not submitted:
                        if self.stop_event.is_set():
                            self._update("CANCELLED")
                            return
                        if time.monotonic() - self.started > 15:
                            raise TimeoutError()
                        submitted = True
                        channel.sendall(payload)
                        deadline = time.monotonic() + 10
                    elif state == "BUSY":
                        self._update("UNCONFIRMED", reason="container_busy")
                        return
                    elif state == "FAILED":
                        self._update("FAILED", reason="spawn_failed")
                        return
                    elif state == "RUNNING":
                        self._update("RUNNING", pid=int(event["pid"]))
                        if not sent_stop:
                            deadline = time.monotonic() + self.info["max_duration_s"] + 10
                    elif state in ("STOPPING", "UNCONFIRMED", "EXITED"):
                        fields = {"reason": event["reason"]}
                        if state == "EXITED":
                            fields["exit_code"] = int(event["exit_code"])
                        self._update(state, **fields)
                        if state == "EXITED":
                            return
                    else:
                        raise ValueError()
        except Exception as exc:
            if self.log_event is not None:
                self.log_event("vla_error", session_id=self.info["session_id"],
                               error_type=type(exc).__name__, error_code=getattr(exc, "code", None),
                               message=str(exc))
            self._update("UNCONFIRMED" if submitted else "FAILED", reason=type(exc).__name__)
        finally:
            if ssh:
                ssh.close()
