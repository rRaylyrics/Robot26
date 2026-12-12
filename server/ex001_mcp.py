#!/usr/bin/env python3
"""EX001 MCP server — direct SDK control of both arms, G grippers and 3 cameras.

Official Client lifecycle plus SDK tools. No automatic handover.
Transport: SSH to xr@ROBOT_HOST -> direct-tcpip tunnel -> resident bridge
(127.0.0.1:5810) that speaks the x2robot SDK (x2://127.0.0.1:50051) inside the
official client container.
"""
from __future__ import annotations

import json
import os
import socket
import sys
import time
import threading
import atexit

if __package__:
    from .vla import Manager
    from . import observation
else:
    from vla import Manager
    import observation

import paramiko
from mcp.types import CallToolResult
from mcp.server.mcpserver import Image, MCPServer

HOST = os.environ.get("EX001_SSH_HOST", "")
USER = os.environ.get("EX001_SSH_USER", "xr")
PASSWORD = os.environ.get("EX001_SSH_PASSWORD")
BRIDGE = (os.environ.get("EX001_BRIDGE_HOST", "127.0.0.1"),
          int(os.environ.get("EX001_BRIDGE_PORT", "5810")))

server = MCPServer(
    "ex001",
    instructions=(
        "Direct low-level control of the EX001 dual-arm robot (Quanta X1 Pro, G grippers). "
        "Use vla_start/status/stop for official inference. EXITED does not certify physical stop. "
        "Positions are metres in each arm's neutral flange frame; roll/pitch/yaw are "
        "extrinsic XYZ radians (Wall-X flange convention). Read state, decide, move in "
        "small increments, and verify with a camera capture after each step."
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
        self._seq = 0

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
        if ready.get("event") != "ready":
            raise OSError("unexpected bridge handshake: %r" % (ready,))

    def _close(self):
        for obj in (self._file, self._chan, self._ssh):
            try:
                if obj is not None:
                    obj.close()
            except Exception:
                pass
        self._ssh = self._chan = self._file = None

    def call(self, cmd, args=None, timeout=120):
        last = None
        attempts = 2 if cmd in {"get_state", "get_joints", "image", "task_status"} else 1
        for attempt in range(1, attempts + 1):
            try:
                if self._file is None:
                    self._open()
                self._seq += 1
                rid = str(self._seq)
                self._file.write((json.dumps({"id": rid, "cmd": cmd, "args": args or {}}) + "\n").encode())
                self._file.flush()
                deadline = time.time() + timeout
                while True:
                    if time.time() > deadline:
                        raise OSError("bridge response timeout")
                    line = self._file.readline()
                    if not line:
                        raise OSError("bridge closed the connection")
                    msg = json.loads(line.decode())
                    if msg.get("id") != rid:
                        continue
                    if msg.get("ok"):
                        return msg["result"]
                    err = msg.get("error") or {}
                    raise RpcError(err.get("code", "error"), err.get("message", ""))
            except (OSError, EOFError, socket.error, paramiko.SSHException) as exc:
                last = exc
                self._close()
                if attempt == attempts:
                    raise
        raise last


_bridge = Bridge()


def _call(cmd, args=None, timeout=120):
    # Bridge.lift({}) reissues the current target, so it is also a write.
    readonly = cmd in {"get_state", "task_status", "image", "get_joints"}
    with _sdk_lock:
        if not readonly and _vla.busy():
            raise RuntimeError("VLA session active or unresolved. SDK writes blocked.")
        if not readonly and _sdk_session:
            args = dict(args or {}, _session=_sdk_session)
        return _bridge.call(cmd, args, timeout)


_sdk_lock = threading.RLock()
_transition = threading.Lock()
_sdk_session = None
_vla = Manager()
atexit.register(_vla.stop_event.set)


@server.tool()
def ex001_vla_start(instruction: str, mode: str = "sync", max_duration_s: float = 15) -> dict:
    """Start one official EX001 Client (sync or rtc), arms only, without home-on-stop.
    Returns STARTING immediately. Poll ex001_vla_status. Never start alongside external control.
    """
    with _transition, _sdk_lock:
        return _vla.start(instruction, mode, max_duration_s,
                          lambda: not _bridge_preflight())


def _bridge_preflight():
    with _sdk_lock:
        return _bridge.call("vla_preflight")


@server.tool()
def ex001_prepare_handoff(empty_at_neutral: bool) -> dict:
    """One-time cold SDK initialization only with confirmed empty arms at neutral. May home."""
    if not empty_at_neutral:
        raise ValueError("Empty neutral pose required")
    with _transition:
        return _call("prepare_handoff")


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
                   speed_m_s: float = 0.07) -> dict:
    """Move one flange to an absolute pose (metres + extrinsic XYZ radians).

    Position is in the arm's neutral frame as reported by ex001_state. Max
    0.15 m / 0.5 rad per call; the tool streams a smooth ramp and reports the
    residual error. Keep roll/pitch/yaw from ex001_state unless reorienting.
    """
    return _call("move_arm", {"arm": arm, "position": [x, y, z],
                              "rpy": [roll, pitch, yaw],
                              "speed_m_s": speed_m_s}, timeout=150)


@server.tool()
def ex001_move_relative(arm: str, dx: float = 0.0, dy: float = 0.0, dz: float = 0.0,
                        droll: float = 0.0, dpitch: float = 0.0, dyaw: float = 0.0,
                        speed_m_s: float = 0.07) -> dict:
    """Move one flange by a delta in metres/radians from its current pose."""
    st = _call("get_state")
    cur = st["arms"][arm]
    pos = [cur["position"][i] + d for i, d in enumerate((dx, dy, dz))]
    rpy = [cur["rpy"][i] + d for i, d in enumerate((droll, dpitch, dyaw))]
    return _call("move_arm", {"arm": arm, "position": pos, "rpy": rpy,
                              "speed_m_s": speed_m_s}, timeout=150)


@server.tool()
def ex001_set_gripper(arm: str, position: float) -> dict:
    """Set gripper opening in radians: 0.0 = closed, ~1.52 = fully open (G gripper)."""
    return _call("set_gripper", {"arm": arm, "position": position}, timeout=90)


@server.tool()
def ex001_get_joints() -> dict:
    """Joint positions (radians) for both arms."""
    return _call("get_joints")


_observer = observation.Observer()
atexit.register(_observer.close)


@server.tool()
def ex001_observe() -> CallToolResult:
    """Read latest head, left wrist, right wrist JPEGs and measured poses/grippers.
    Includes per-sensor timestamps, skew, cache sequence, owner and VLA status.
    """
    return observation.result(_observer.observe(), _vla.status())


@server.tool()
def ex001_capture(camera: str = "head") -> Image:
    """Capture one camera: head (front RGB), left_wrist or right_wrist (JPEG)."""
    res = _call("image", {"camera": camera, "include_b64": True}, timeout=90)
    import base64
    return Image(data=base64.b64decode(res["jpeg_b64"]), format="jpeg")


@server.tool()
def ex001_hold() -> dict:
    """Re-send the current pose so both arms hold position."""
    return _call("hold", timeout=90)


@server.tool()
def ex001_lift(delta: float = 0.0, position: float | None = None) -> dict:
    """Raise/lower the torso lift column (metres). Use it when the arms run out
    of vertical reach; the arm pose rides along with the lift."""
    args = {"delta": delta} if position is None else {"position": position}
    return _call("lift", args, timeout=90)


@server.tool()
def ex001_lift_state() -> dict:
    """Current lift column position in metres."""
    return _call("lift", {}, timeout=60)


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