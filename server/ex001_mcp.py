#!/usr/bin/env python3
"""EX001 MCP server — direct SDK control of both arms, G grippers and 3 cameras.

Official Client lifecycle plus SDK tools. No automatic handover.
Transport: SSH to xr@ROBOT_HOST -> direct-tcpip tunnel -> resident bridge
(127.0.0.1:5810) that speaks the x2robot SDK (x2://127.0.0.1:50051) inside the
official client container.
"""
from __future__ import annotations

import json
import uuid
import os
import socket
import sys
import time
import threading
import atexit

if __package__:
    from .run_log import LoggedServer, RunLog
    from .vla import Manager, wallx_api_key
    from . import observation, strategy
else:
    from run_log import LoggedServer, RunLog
    from vla import Manager, wallx_api_key
    import observation, strategy

import paramiko
from mcp.types import CallToolResult, TextContent
from mcp.server.mcpserver import Image

HOST = os.environ.get("EX001_SSH_HOST", "")
USER = os.environ.get("EX001_SSH_USER", "xr")
PASSWORD = os.environ.get("EX001_SSH_PASSWORD")
BRIDGE = (os.environ.get("EX001_BRIDGE_HOST", "127.0.0.1"),
          int(os.environ.get("EX001_BRIDGE_PORT", "5810")))

_run_log = RunLog(wallx_api_key)
server = LoggedServer(
    "ex001", run_log=_run_log,
    instructions=(
        "Direct low-level control of the EX001 dual-arm robot (Quanta X1 Pro, G grippers). "
        "For competition, first read ex001_strategy_guide and ex001_case_policy. "
        "Use vla_start/status/stop for official inference. EXITED does not certify physical stop. "
        "Positions are metres in each arm's neutral flange frame; roll/pitch/yaw are "
        "extrinsic XYZ radians (Wall-X flange convention). Read state, decide, move in "
        "small increments, and verify with a camera capture after each step. "
        "Recover autonomously. For REPLAN, poll motion status until no active writer, "
        "obtain fresh observation, verify ownership and continue remaining work from actual state. "
        "Never replay uncertain deltas or undo explicit cancellation."
    ),
)


class RpcError(RuntimeError):
    def __init__(self, code, message):
        super().__init__("%s: %s" % (code, message))
        self.code = code
        self.message = message


class Bridge:
    """One persistent tunnel; reconnects on transport failure only."""

    def __init__(self):
        self._ssh = None
        self._chan = None
        self._file = None
        self._motion_protocol = None
        self._heartbeat = False
        self._seq = 0
        self._io = threading.Lock()

    def _open(self):
        if not HOST or not PASSWORD:
            raise RpcError('missing_config', 'Set EX001_SSH_HOST and EX001_SSH_PASSWORD')
        self._ssh = paramiko.SSHClient()
        self._ssh.load_system_host_keys(os.path.expanduser("~/.ssh/known_hosts"))
        self._ssh.connect(HOST, 22, USER, PASSWORD, timeout=15,
                          look_for_keys=False, allow_agent=False)
        self._chan = self._ssh.get_transport().open_channel(
            "direct-tcpip", BRIDGE, ("127.0.0.1", 0))
        self._chan.settimeout(180)
        self._file = self._chan.makefile("rwb")
        ready = json.loads(self._file.readline().decode())
        self._motion_protocol = ready.get("motion_protocol")
        self._heartbeat = ready.get("motion_heartbeat") is True
        if ready.get("event") != "ready":
            raise OSError("unexpected bridge handshake: %r" % (ready,))

    def _close(self):
        for obj in (self._file, self._chan, self._ssh):
            try:
                if obj is not None:
                    obj.close()
            except Exception:
                pass
        self._ssh = self._chan = self._file = self._motion_protocol = None

    def call(self, cmd, args=None, timeout=120):
        with self._io:
            return self._request(cmd, args, timeout)

    def _request(self, cmd, args, timeout):
        last = None
        attempts = 2 if cmd in _READS else 1
        for attempt in range(1, attempts + 1):
            try:
                if self._file is None:
                    self._open()
                if cmd in _MOTIONS and self._motion_protocol != 1:
                    raise RpcError("bridge_version", "Update Bridge before issuing Phase 4 motion")
                live = self._heartbeat and (cmd in _MOTIONS or cmd == "motion_recover")
                self._chan.settimeout(min(5, timeout) if live else timeout)
                self._seq += 1
                rid = str(self._seq)
                self._file.write((json.dumps({"id": rid, "cmd": cmd, "args": args or {}}, allow_nan=False) + "\n").encode())
                self._file.flush()
                deadline = time.time() + timeout
                while True:
                    if time.time() > deadline:
                        raise OSError("bridge response timeout")
                    line = self._file.readline()
                    if not line:
                        raise OSError("bridge closed the connection")
                    try:
                        msg = json.loads(line.decode())
                    except ValueError as exc:
                        raise OSError("Incomplete Bridge reply") from exc
                    if msg.get("id") != rid:
                        raise OSError("Bridge response ID mismatch")
                    if live and msg.get("event") == "motion_alive":
                        continue
                    if msg.get("ok"):
                        return msg["result"]
                    err = msg.get("error") or {}
                    raise RpcError(err.get("code", "error"), err.get("message", ""))
            except (OSError, EOFError, ValueError, paramiko.SSHException) as exc:
                last = exc
                self._close()
                if attempt == attempts:
                    raise
        raise last


_bridge = Bridge()
_motion_bridge = Bridge()
_interrupt = Bridge()
_read_bridge = Bridge()
_motion_gate = threading.Lock()
_READS = {"get_state", "task_status", "image", "get_joints", "lift_state", "motion_status"}
_MOTIONS = {"move_arm", "set_gripper", "hold", "motion_sequence"}


_LINK_ERRORS = (OSError, EOFError, paramiko.SSHException)


def _deliver(cmd, args, timeout):
    """Keep the local motion gate until the original writer has been reconciled."""
    args = dict(args, _recoverable=True)
    mid = args["motion_id"]
    started = time.monotonic()
    missing_allowed = True
    try:
        return _motion_bridge.call(cmd, args, timeout)
    except RpcError as exc:
        if exc.code != "duplicate":
            raise
        missing_allowed = False
    except _LINK_ERRORS:
        pass
    for delay in (.05, .2, .5, 1., 2., 3., 3., 3.):
        time.sleep(delay)
        try:
            outcome = _motion_bridge.call("motion_recover", {"cmd": cmd, "args": args}, timeout)
            if outcome["delivery"] == "RECORDED":
                reply = outcome["reply"]
                if reply.get("motion_id") != mid:
                    raise RpcError("uncertain", "Unexpected recovery response")
                if cmd != "motion_sequence" and reply.get("error"):
                    error = reply["error"]
                    raise RpcError(error["code"], mid + ": " + error["message"])
                return dict(reply, recovered=True)
            if outcome["delivery"] == "ABSENT" and missing_allowed and time.monotonic()-started < 12:
                missing_allowed = False
                return dict(_motion_bridge.call(cmd, args, timeout), recovered=True)
        except _LINK_ERRORS:
            continue
        except RpcError as exc:
            if exc.code in ("uncertain", "unknown_command"):
                raise RpcError("uncertain", "Recovery journal unavailable") from exc
            if exc.code not in ("duplicate", "busy"):
                raise
    raise RpcError("outcome_unknown", f"{mid}: refresh observation and replan; do not replay")


def _call(cmd, args=None, timeout=120):
    if cmd in _READS:
        return _read_bridge.call(cmd, args, timeout)
    with _sdk_lock:
        if _motion_gate.locked() or _vla.busy():
            raise RuntimeError("VLA or SDK motion active or unresolved. SDK writes blocked.")
        if _sdk_session:
            args = dict(args or {}, _session=_sdk_session)
        if cmd not in _MOTIONS:
            return _bridge.call(cmd, args, timeout)
        _motion_gate.acquire()
    try:
        return _deliver(cmd, args, timeout)
    finally:
        _motion_gate.release()


def _motion(cmd, args, motion_id=None):
    mid = motion_id if motion_id is not None else uuid.uuid4().hex
    try:
        return _call(cmd, dict(args, motion_id=mid), timeout=150)
    except RpcError as exc:
        if exc.code not in {"outcome_unknown", "replan", "uncertain"}:
            raise
        return _replan(mid, exc.code)


def _replan(mid, reason):
    # Give the autonomous agent a new measured starting point, never a blind replay.
    result = dict(motion_id=mid, state="REPLAN", reason=reason,
                  next_action="Observe task progress, plan remaining work from actual state. Never replay a delta.")
    try:
        result["last_motion"] = _call("motion_status", {"motion_id": mid}, timeout=5)
        result["measured"] = _call("get_state", timeout=5)
    except (RpcError, OSError, EOFError, paramiko.SSHException):
        result["next_action"] = "Reconnect using read-only status and observe, then replan."
    return result


@server.tool()
def ex001_strategy_guide() -> str:
    """Read the shared Codex / DeepSeek competition guide. No robot access."""
    return strategy.guide()


@server.tool()
def ex001_case_policy(demo: int, case: int, elapsed_s: float,
                      signal: str = "review", wrap_s: int = 30) -> dict:
    """Read A-board checks and advice only. Supply official elapsed seconds, demo 1..5,
    case 1..6. Signal: stop, unsafe, uncertain, deviation, complete or review in priority
    order. wrap_s (0..120) is unscored. No execution, timer or automatic scoring.
    """
    return strategy.policy(demo, case, elapsed_s, wrap_s, signal)


@server.tool()
def ex001_log_decision(goal: str, evidence: str, action: str, reason: str,
                       outcome: str = "", session_id: str | None = None,
                       motion_id: str | None = None) -> dict:
    """Record a short audit summary for an agent decision without accessing the robot.

    Record the observable evidence, intended action and reason before a meaningful
    change, then record its verified outcome with the same motion or session ID.
    """
    if not all(value.strip() for value in (goal, evidence, action, reason)):
        raise ValueError("goal, evidence, action and reason are required")
    if not _run_log.write("agent_decision", goal=goal, evidence=evidence, action=action,
                          reason=reason, outcome=outcome, session_id=session_id, motion_id=motion_id):
        raise OSError("Decision log could not be written")
    return {"recorded": True}


@server.tool()
def ex001_motion_status(motion_id: str | None = None) -> dict:
    """Current/latest SDK motion or persisted summary by ID. UNKNOWN must not be replayed."""
    return _call("motion_status", {"motion_id": motion_id})


@server.tool()
def ex001_motion_cancel(motion_id: str) -> dict:
    """Request interruption of the named arm/gripper stream. Poll status and verify pose."""
    return _interrupt.call("motion_cancel", {"motion_id": motion_id}, timeout=5)


_sdk_lock = threading.RLock()
_transition = threading.Lock()
_sdk_session = None
_vla = Manager(log_event=_run_log.write)
atexit.register(_vla.stop_event.set)


@server.tool()
def ex001_vla_start(instruction: str, mode: str = "sync", max_duration_s: float = 15) -> dict:
    """Start one official EX001 Client (sync or rtc), arms only, without home-on-stop.
    Returns STARTING immediately. Poll ex001_vla_status. Never start alongside external control.
    """
    with _transition, _sdk_lock:
        if _motion_gate.locked():
            raise RuntimeError("SDK motion in progress")
        return _vla.start(instruction, mode, max_duration_s,
                          lambda: not _bridge_preflight())


def _bridge_preflight():
    with _sdk_lock:
        return _bridge.call("vla_preflight")


@server.tool()
def ex001_prepare_handoff(empty_at_neutral: bool, stopped_session_id: str | None = None) -> dict:
    """One-time cold SDK initialization only with confirmed empty arms at neutral. May home."""
    if not empty_at_neutral:
        raise ValueError("Empty neutral pose required")
    global _sdk_session
    with _transition, _sdk_lock:
        result = _call("prepare_handoff", {"stopped_session_id": stopped_session_id,
                                           "empty_at_neutral": True})
        _sdk_session = result["session_id"]
        return result


@server.tool()
def ex001_takeover(session_id: str) -> dict:
    """Stop the named Client and adopt an already running SDK task after measured settling."""
    global _sdk_session
    with _transition:
        status = _vla.status()
        if not session_id or status.get("session_id") != session_id:
            raise ValueError("Expected current VLA session_id")
        if status["state"] == "RUNNING":
            _vla.stop(session_id)
        deadline = time.monotonic() + 10
        while _vla.status()["state"] in ("RUNNING", "STOPPING"):
            if time.monotonic() >= deadline:
                raise TimeoutError("Client stop unconfirmed")
            time.sleep(.04)
        status = _vla.status()
        if (status["state"] != "EXITED" or status.get("exit_code") != 0
                or status.get("reason") not in ("stop", "timeout")):
            raise RuntimeError("No confirmed clean Client exit")
        with _sdk_lock:
            result = _call("takeover", {"session_id": session_id})
            _sdk_session = session_id
            return result


@server.tool()
def ex001_vla_status() -> dict:
    """Get this MCP process's session. RUNNING means process spawned, not inference ready."""
    return _vla.status()


@server.tool()
def ex001_vla_stop(session_id: str) -> dict:
    """Request targeted SIGINT. Poll status until EXITED. This does not confirm physical stop."""
    return _vla.stop(session_id)


def _f(v):
    return round(float(v), 4)


@server.tool()
def ex001_state() -> dict:
    """Read both arm end-effector poses and both gripper positions.

    Returns metres/quaternions/RPY per arm plus the arm's native frame name
    (left_arm_neutral / right_arm_neutral) and the control-session flag.
    """
    st = _call("get_state")
    out = {"control": st["control"], "arms": {}, "grippers": st["grippers"], "ts": st["ts"]}
    for side, arm in st["arms"].items():
        out["arms"][side] = {
            "position": [_f(v) for v in arm["position"]],
            "rpy": [_f(v) for v in arm["rpy"]],
            "quaternion": [_f(v) for v in arm["quaternion"]],
            "frame": arm["frame"],
        }
    return out


@server.tool()
def ex001_task() -> dict:
    """Vendor task state (type 5 = SDK session running, 15 = emergency stop)."""
    return _call("task_status")


@server.tool()
def ex001_enter_control() -> dict:
    """Take over the robot: start the SDK task, set SDK work mode, end-pose control."""
    return _call("enter_control", timeout=150)


@server.tool()
def ex001_release_control() -> dict:
    """Hand the robot back to the vendor app. The arms relax by ~2 cm — never
    release while holding an object."""
    return _call("release_control", timeout=90)


@server.tool()
def ex001_move_arm(arm: str, x: float, y: float, z: float,
                   roll: float, pitch: float, yaw: float,
                   speed_m_s: float = 0.07, motion_id: str | None = None) -> dict:
    """Move one flange to an absolute pose (metres + extrinsic XYZ radians).

    Position is in the arm's neutral frame as reported by ex001_state. Max
    0.15 m / 0.5 rad per call; the tool streams a smooth ramp and reports the
    residual error. Keep roll/pitch/yaw from ex001_state unless reorienting.
    """
    return _motion("move_arm", {"arm": arm, "position": [x, y, z],
                              "rpy": [roll, pitch, yaw],
                              "speed_m_s": speed_m_s}, motion_id)


@server.tool()
def ex001_move_relative(arm: str, dx: float = 0.0, dy: float = 0.0, dz: float = 0.0,
                        droll: float = 0.0, dpitch: float = 0.0, dyaw: float = 0.0,
                        speed_m_s: float = 0.07, motion_id: str | None = None) -> dict:
    """Move relative to the measured pose under the Bridge writer lock."""
    return _motion("move_arm", {"arm": arm, "delta": [dx, dy, dz], "drpy": [droll, dpitch, dyaw],
                                "speed_m_s": speed_m_s}, motion_id)


@server.tool()
def ex001_set_gripper(arm: str, position: float, motion_id: str | None = None) -> dict:
    """Set gripper opening in radians (0 closed to 1.526 open)."""
    return _motion("set_gripper", {"arm": arm, "position": position}, motion_id)


@server.tool()
def ex001_motion_sequence(steps: list[dict], cameras: str = "head",
                          motion_id: str | None = None) -> CallToolResult:
    """Run 1..16 steps. Each arm step accepts left and/or right targets plus speed_m_s
    (0.01..0.07). Each target takes position or delta [x,y,z] in m, optional rpy or
    drpy [roll,pitch,yaw] in rad. Gripper step: {"gripper":"left","position":0.5}.
    Example: [{"left":{"delta":[0,0,0.02]},"right":{"delta":[0,0,0.02]}}].
    cameras: comma-separated names or empty for no images. Use a unique 32 lowercase
    hex motion_id per intent. On failure inspect completed count; never replay blindly.
    """
    names = tuple(dict.fromkeys(x.strip() for x in cameras.split(",") if x.strip()))
    if (cameras and not names) or any(x not in observation.CAMERAS for x in names):
        raise ValueError("Invalid camera selection")
    result = _motion("motion_sequence", {"steps": steps}, motion_id)
    if result.get("error") and result["error"]["code"] == "replan":
        result.update(_replan(result["motion_id"], "replan"))
    if names:
        try:
            packet = _observer.observe(names, fresh=True)
            packet["meta"]["motion"] = result
            return observation.result(packet, _vla.status())
        except Exception as exc:
            result["observation_error"] = type(exc).__name__ + ": motion already processed; retry observation only"
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(result))],
                          structured_content=result)


@server.tool()
def ex001_move_both(left: dict, right: dict, speed_m_s: float = .07,
                    cameras: str = "head", motion_id: str | None = None) -> CallToolResult:
    """Shared ramp for two arms. Each takes position or delta [x,y,z] in m and optional
    rpy or drpy in rad. Returns a fresh observation by default. No collision planning.
    """
    if not left or not right:
        raise ValueError("Both targets required")
    return ex001_motion_sequence([{"left": left, "right": right, "speed_m_s": speed_m_s}],
                                 cameras, motion_id)


@server.tool()
def ex001_get_joints() -> dict:
    """Joint positions (radians) for both arms."""
    return _call("get_joints")


_observer = observation.Observer()
atexit.register(_observer.close)


@server.tool()
def ex001_observe(cameras: str = "head,left_wrist,right_wrist") -> CallToolResult:
    """Read latest camera JPEGs and measured poses/grippers.
    Pass a comma-separated subset of head, left_wrist, right_wrist to cut per-frame
    cost. Includes per-sensor timestamps, skew, cache sequence, owner and VLA status.
    """
    names = tuple(dict.fromkeys(name.strip() for name in cameras.split(",") if name.strip()))
    if not names or any(name not in observation.CAMERAS for name in names):
        raise ValueError("Expected comma list of head, left_wrist, right_wrist")
    return observation.result(_observer.observe(names), _vla.status())


@server.tool()
def ex001_capture(camera: str = "head") -> Image:
    """Capture one camera: head (front RGB), left_wrist or right_wrist (JPEG)."""
    res = _call("image", {"camera": camera, "include_b64": True}, timeout=90)
    import base64
    return Image(data=base64.b64decode(res["jpeg_b64"]), format="jpeg")


@server.tool()
def ex001_hold(motion_id: str | None = None) -> dict:
    """Re-send the current pose so both arms hold position."""
    return _motion("hold", {}, motion_id)


@server.tool()
def ex001_lift(delta: float = 0.0, position: float | None = None) -> dict:
    """Raise/lower the torso lift column (metres). Use it when the arms run out
    of vertical reach; the arm pose rides along with the lift."""
    args = {"delta": delta} if position is None else {"position": position}
    return _call("lift", args, timeout=90)


@server.tool()
def ex001_lift_state() -> dict:
    """Current lift column position in metres."""
    return _call("lift_state", {}, timeout=60)


@server.tool()
def ex001_clear_estop() -> dict:
    """Release a software emergency stop (source=UI). Hardware e-stop must be
    released by hand first."""
    return _call("clear_estop", {"source": "ui"}, timeout=60)


if __name__ == "__main__":
    if "--check" in sys.argv:
        print(json.dumps(ex001_state(), indent=2))
    else:
        server.run()