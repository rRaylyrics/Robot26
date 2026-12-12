"""Linux arbitration shared by Bridge and the temporary official Client supervisor."""
import fcntl
import json
import math
import os
from pathlib import Path
import time
from contextlib import contextmanager

LOCK = "/tmp/ex001-vla.lock"
SIDES = ("left", "right")


def check_clients():
    for cmdline in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            argv = cmdline.read_bytes().split(b"\0")
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
        if any(os.path.basename(arg) in (b"start_ex001.py", b"start_desktop.py",
                                         b"start_ex001.sh", b"start_desktop.sh") for arg in argv):
            raise RuntimeError("External official Client present")


@contextmanager
def exclusive():
    with open(LOCK, "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        check_clients()
        yield lock


def record(lock):
    path = Path(lock.name + ".owner")
    return json.loads(path.read_text()) if path.exists() else {"owner": "IDLE"}


def mark(lock, owner, session_id):
    path = Path(lock.name + ".owner")
    tmp = path.with_suffix(".new")
    tmp.write_text(json.dumps({"owner": owner, "session_id": session_id}))
    tmp.replace(path)


def verify_still(read, count=7, interval=.07):
    """Check both flanges and grippers across a fresh, bounded sample window."""
    start = time.monotonic()
    prev = {}
    peak = {k: {"position_mm": 0., "rotation_rad": 0., "gripper": 0.} for k in SIDES}
    for i in range(count):
        if i:
            time.sleep(interval)
        s = read()
        if not i:
            first = s
        for k in SIDES:
            arm = s["arms"][k]
            a0 = first["arms"][k]
            stamp = arm["stamp"]["sec"] + arm["stamp"]["nanosec"] * 1e-9
            if not (stamp > prev.get(k, 0) and abs(time.time() - stamp) < .25):
                raise RuntimeError("Stale pose: " + k)
            prev[k] = stamp
            q = arm["quaternion"]
            g = s["grippers"][k]["position"]
            if not all(math.isfinite(x) for x in [*arm["position"], *q, g]) or abs(math.hypot(*q)-1) > .001:
                raise RuntimeError("Invalid pose or gripper")
            dot = abs(sum(x*y for x, y in zip(q, a0["quaternion"])))
            cosine = min(1., dot / (math.hypot(*q)*math.hypot(*a0["quaternion"])))
            d = peak[k]
            d["position_mm"] = max(d["position_mm"], 1000*math.dist(arm["position"], a0["position"]))
            d["rotation_rad"] = max(d["rotation_rad"], 2*math.acos(cosine))
            d["gripper"] = max(d["gripper"], abs(g-first["grippers"][k]["position"]))
            if d["position_mm"] > 2 or d["rotation_rad"] > .02 or d["gripper"] > .015:
                raise RuntimeError("Motion detected during handoff: " + k)
    elapsed = time.monotonic()-start
    if elapsed > 2:
        raise RuntimeError("Observation window timed out")
    return {"state": s, "peak": peak, "window_s": elapsed, "samples": count}

def current_owner():
    path = Path(LOCK + ".owner")
    return json.loads(path.read_text())["owner"] if path.exists() else "IDLE"
