"""Run inside the Linux client container via docker exec -i. No files installed."""
import sys
sys.path.insert(0, "/opt/xr/runtime/ex001-sdk/bridge")
import handoff
import json
import os
import select
import signal
import subprocess
import time

SCRIPT = "/opt/xr/bot/x2robot_client/share/x2robot_client/scripts/start_ex001.sh"


def client_args(config):
    rtc = config["mode"] == "rtc"
    params = {
        "action_horizon": 32, "control_dt": 0.005,
        "interpolate_multiplier": 8 if rtc else 7,
        "async_params": {
            "algorithm": "training_time_rtc" if rtc else "sync",
            "api_key": config["key"],
        },
    }
    args = ["bash", SCRIPT, "--attach", "--model-address", config["endpoint"],
            "--infer-type", "async" if rtc else "sync",
            "--instruction", config["instruction"],
            "--embodiment", "teletwin_desktop/gripper-g"]
    if rtc:
        args.extend(["--camera-resize-width", "448"])
    return args + ["--return-body", '{"car_pose":false,"head_pose":false,"lift":false}',
                   "--infer-params", json.dumps(params, separators=(",", ":"))]


def emit(state, **details):
    try:
        print(json.dumps(dict(state=state, **details)), flush=True)
    except BrokenPipeError:
        pass


def alive(group):
    try:
        os.killpg(group, 0)
        return True
    except ProcessLookupError:
        return False


def supervise(args, duration, lease=4, grace=5, session_id=None):
    # One cooperating supervisor per container. Never signal by process name.
    try:
        return run_exclusive(args, duration, lease, grace, session_id)
    except (BlockingIOError, RuntimeError):
        emit("BUSY")


def run_exclusive(args, duration, lease, grace, session_id):
    with handoff.exclusive() as lock:
        previous = handoff.record(lock)
        if previous["owner"] in ("VLA", "FAULT"):
            emit("BUSY")
            return
        handoff.mark(lock, "VLA", session_id)
        try:
            proc = subprocess.Popen(args, start_new_session=True,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
        except OSError:
            handoff.mark(lock, previous["owner"], previous.get("session_id"))
            emit("FAILED", reason="spawn_failed")
            return
        start = heartbeat = time.monotonic()
        reason = None
        try:
            emit("RUNNING", pid=proc.pid)
            while True:
                now = time.monotonic()
                if proc.poll() is not None:
                    reason = "unexpected_exit"
                    break
                if now - start >= duration:
                    reason = "timeout"
                    break
                if now - heartbeat >= lease:
                    reason = "heartbeat_lost"
                    break
                if select.select([0], [], [], 0.05)[0]:
                    data = os.read(0, 4096)
                    if not data or b"S" in data:
                        reason = "stop" if data else "disconnected"
                        break
                    if b"H" in data:
                        heartbeat = now
        finally:
            if alive(proc.pid):
                try:
                    os.killpg(proc.pid, signal.SIGINT)
                except ProcessLookupError:
                    pass
                emit("STOPPING", reason=reason)
                deadline = time.monotonic() + grace
                reported = False
                while proc.poll() is None or alive(proc.pid):
                    if not reported and time.monotonic() >= deadline:
                        emit("UNCONFIRMED", reason="group_still_present")
                        reported = True
                    time.sleep(0.05)
            code = proc.wait()
            clean = code == 0 and reason in ("stop", "timeout")
            handoff.mark(lock, "STOPPED" if clean else "FAULT", session_id)
    emit("EXITED", reason=reason, exit_code=code)


if __name__ == "__main__":
    # Read one JSON line without buffering subsequent heartbeat/stop bytes.
    emit("READY")
    config = json.loads(sys.stdin.buffer.readline(32768))
    supervise(client_args(config), config["duration"], session_id=config["session_id"])
