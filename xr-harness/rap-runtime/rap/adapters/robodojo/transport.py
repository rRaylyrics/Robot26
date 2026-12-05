"""Private local IPC to an Isaac Python worker, not a second public robot service."""
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import threading
import time
import tempfile

MAX_MESSAGE = 32 * 1024 * 1024


def send(sock, value):
    data = json.dumps(value, allow_nan=False, separators=(",", ":")).encode()
    if len(data) > MAX_MESSAGE:
        raise ValueError("worker message exceeds 32 MiB")
    sock.sendall(struct.pack("!I", len(data)) + data)


def receive(sock):
    def exact(size):
        data = bytearray()
        while len(data) < size:
            chunk = sock.recv(size - len(data))
            if not chunk:
                raise EOFError("RoboDojo worker disconnected")
            data.extend(chunk)
        return bytes(data)
    size = struct.unpack("!I", exact(4))[0]
    if size > MAX_MESSAGE:
        raise ValueError("worker message exceeds 32 MiB")
    return json.loads(exact(size))


class Channel:
    def __init__(self, args, *, env, directory, log, pass_fds=(), timeout=300):
        self.lock = threading.Lock()
        self.closed = False
        self.error = ""
        self.socket, child = socket.socketpair()
        self.socket.settimeout(timeout)
        try:
            with log.open("ab") as output:
                self.process = subprocess.Popen([*args, "--fd", str(child.fileno())],
                    pass_fds=(child.fileno(), *pass_fds), env=env, cwd=directory,
                    stdout=output, stderr=subprocess.STDOUT)
            hello = receive(self.socket)
            if not hello.get("ok"):
                raise RuntimeError(hello.get("error", "child initialization failed"))
            self.info = hello["result"]
            self.socket.settimeout(300)
        except BaseException:
            self.terminate()
            self.socket.close()
            raise
        finally:
            child.close()

    def call(self, method, **params):
        with self.lock:
            if self.closed:
                raise RuntimeError(f"worker is closed: {self.error}")
            try:
                send(self.socket, {"method": method, "params": params})
                response = receive(self.socket)
            except (OSError, EOFError, ValueError) as exc:
                self.error = f"{method}: {type(exc).__name__}: {exc}"
                self.closed = True
                self.terminate()
                self.socket.close()
                raise
            if not response["ok"]:
                error = response.get("error", "worker operation failed")
                if response.get("type") == "ValueError":
                    raise ValueError(error)
                raise RuntimeError(error)
            return response["result"]

    def terminate(self):
        process = getattr(self, "process", None)
        if process and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)

    def close(self):
        if self.closed:
            return
        try:
            # All roles acknowledge only after their resources are finalized.
            self.call("close")
            self.process.wait(timeout=15)
        finally:
            self.closed = True
            self.socket.close()
            self.terminate()


class WorkerProcess:
    def __init__(self, *, root, python=None, task="stack_bowls", seed=0,
                 device="cuda:0", log_dir=".rap/robodojo", startup_timeout=600,
                 rgb_stream_bind=None, rgb_stream_url=None,
                 whep_bind=None, whep_url=None, whep_udp_port=8189):
        from .frames import SIZE, Frames
        from .preview import stream_descriptions
        if bool(rgb_stream_bind) != bool(rgb_stream_url):
            raise ValueError("configure both RGB stream bind and public URL")
        streams = stream_descriptions(rgb_stream_url) if rgb_stream_url else {}
        from .whep import stream_descriptions as whep_descriptions
        if bool(whep_bind) != bool(whep_url):
            raise ValueError("configure both WHEP bind and public URL")
        whep_streams = whep_descriptions(whep_url) if whep_url else {}
        if not root or not (Path(root) / "env/robot_manager/robot_manager.py").is_file():
            raise ValueError("--robodojo-root must point to the pinned RoboDojo native-executor checkout")
        directory = Path(log_dir).resolve()
        directory.mkdir(parents=True, exist_ok=True)
        self.log_path = directory / "worker.log"
        self.channels = {}
        # Unlinked shared mmap; container /tmp is tmpfs. No persistent frame files.
        self.frames_file = tempfile.TemporaryFile(prefix="rap-frames-")
        self.frames_file.truncate(SIZE)
        self.frames_fd = self.frames_file.fileno()
        self.health_frames = Frames(self.frames_fd)
        env = dict(os.environ)
        package_root = str(Path(__file__).resolve().parents[3])
        env["PYTHONPATH"] = os.pathsep.join(filter(None, [package_root, env.get("PYTHONPATH")]))
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        # Tiny calibration matrices do not benefit from a machine-wide BLAS pool.
        env.update(OPENBLAS_NUM_THREADS='1', MKL_NUM_THREADS='1')
        cpu_env = {**env, 'OMP_NUM_THREADS': '1', 'NUMEXPR_NUM_THREADS': '1'}
        executable = python or sys.executable
        # Isaac 6.1 bundles an OpenCV without FFmpeg. Keep CPU video decoding
        # in its own environment instead of replacing the simulator's packages.
        media_python = os.environ.get("RAP_MEDIA_PYTHON", executable)
        common = ["--frames-fd", str(self.frames_fd), "--output", str(directory)]
        try:
            self.channels["control"] = Channel([executable, "-m", "rap.adapters.robodojo.worker",
                *common, "--root", str(Path(root).resolve()), "--task", task, "--seed", str(seed),
                "--device", device], env=env, directory=directory, log=self.log_path,
                pass_fds=(self.frames_fd,), timeout=startup_timeout)
            self.info = self.channels["control"].info
            self.control_step = 0
            for role in ("state", "record"):
                self.channels[role] = Channel([media_python, "-m", "rap.adapters.robodojo.media",
                    *common, "--role", role], env=cpu_env, directory=directory,
                    log=directory / (role + ".log"), pass_fds=(self.frames_fd,))
            if streams:
                self.channels["preview"] = Channel([media_python, "-m", "rap.adapters.robodojo.preview",
                    "--frames-fd", str(self.frames_fd), "--bind", rgb_stream_bind], env=cpu_env,
                    directory=directory, log=directory / "preview.log", pass_fds=(self.frames_fd,))
                self.info["rgb_streams"] = streams
            if whep_streams:
                self.channels["whep"] = Channel([media_python, "-m", "rap.adapters.robodojo.whep",
                    "--frames-fd", str(self.frames_fd), "--bind", whep_bind, "--url", whep_url,
                    "--udp-port", str(whep_udp_port)], env=cpu_env, directory=directory,
                    log=directory / "whep.log", pass_fds=(self.frames_fd,))
                self.info["rgb_streams"] = whep_streams
        except BaseException:
            self.close()
            raise

    def cached_health(self):
        control = self.channels['control']
        if control.closed or control.process.poll() is not None:
            return {'ready': False, 'error': control.error or 'control worker exited'}
        result = self.health_frames.health()
        stamp = int(result.get('timestamp_unix_ns', 0))
        if not 0 <= time.time_ns() - stamp <= 2_000_000_000:
            return {**result, 'ready': False, 'error': 'capture cache stale'}
        return result

    def call(self, method, **params):
        if method == "describe":
            return self.info
        if method == 'world_clock_state':
            state = self.cached_health()
            if not state['ready']:
                raise RuntimeError(state.get('error') or 'simulation clock unavailable')
            return dict(episode_id=state['episode_id'], physics_step=state['physics_steps'],
                physics_dt_s=state['physics_dt_s'], decimation=state['decimation'],
                simulation_time_s=state['simulation_time_s'], timestamp_unix_ns=state['timestamp_unix_ns'])
        if method in ("snapshot", "env_state", "env_snapshot", 'recording_frame'):
            result = self.channels["state"].call(method, **params)
            if method != "snapshot":
                # The media process can outlive Isaac; its last capture is not liveness.
                control = self.channels["control"]
                code = control.process.poll()
                if control.closed or code is not None:
                    if result is None:
                        raise RuntimeError(control.error or f'control worker exited ({code})')
                    result = {**result, "ready": False,
                              "error": control.error or f"control worker exited ({code})"}
            return result
        if "recording" in method:
            if method in ("start_action_recording", "stop_action_recording") and "action_id" in params:
                params["step"] = self.control_step
            return self.channels["record"].call(method, **params)
        result = self.channels["control"].call(method, **params)
        if method == "tick":
            self.control_step = result["steps"]
        if method == "reset":
            self.control_step = result.get("steps", 0)
            self.info["current_task"] = result["task"]
            self.info["completion"] = result.pop("completion")
            # Finalize only after a successful reset. Invalid reset requests
            # must not stop a manual recording. Reset captures are not video frames.
            self.call("stop_recording")
            self.call("stop_action_recording")
        return result

    def close(self):
        try:
            for role in ("whep", "preview", "record", "state", "control"):
                channel = self.channels.get(role)
                if channel:
                    try:
                        channel.close()
                    except Exception:
                        channel.terminate()
        finally:
            if self.frames_fd is not None:
                self.health_frames.close()
                self.frames_file.close()
                self.frames_fd = None
