#!/usr/bin/env python3
"""EX001 SDK bridge — JSONL control plane for the x2robot SDK Server.

Runs inside the EX001 client container (host network), talks to
x2://127.0.0.1:50051 with the official x2robot SDK, and exposes a tiny
request/response protocol over stdio or TCP.  No Wall-X involvement.

Wire format (one JSON object per line):
  -> {"id": "1", "cmd": "get_state", "args": {}}
  <- {"id": "1", "ok": true, "result": {...}}
  <- {"id": "1", "ok": false, "error": {"code": "...", "message": "..."}}
"""
from __future__ import annotations

import argparse
import handoff
import base64
import json
import math
import os
import signal
import re
import shlex
import socket
import subprocess
import sys
import threading
import time
import traceback

SDK_ROOT = os.environ.get("EX001_SDK_ROOT", "/opt/xr/runtime/ex001-sdk")
for _p in (os.path.join(SDK_ROOT, "py"), os.path.join(SDK_ROOT, "deps")):
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

import x2robot  # noqa: E402
from x2robot.geometry_msgs import Point, Pose, Quaternion  # noqa: E402
from x2robot.sdk import (  # noqa: E402
    GripperPosition,
    ManipulatorControlMode,
    ManipulatorControlModeParam,
    RobotModeParam,
    RobotWorkMode,
)

DEFAULT_URI = os.environ.get("EX001_SDK_URI", "x2://127.0.0.1:50051")
MODEL = os.environ.get("EX001_SDK_MODEL", "quanta_x1")
GRIPPER_MAX = float(os.environ.get("EX001_GRIPPER_MAX", "1.526"))
MAX_STEP_M = float(os.environ.get("EX001_MAX_STEP_M", "0.15"))
MAX_STEP_RAD = float(os.environ.get("EX001_MAX_STEP_RAD", "0.5"))
STATE_DIR = os.path.join(SDK_ROOT, "state")


# ---------------------------------------------------------------- rotations
def mat_from_rpy(roll: float, pitch: float, yaw: float):
    cr, sr = math.cos(roll), math.sin(roll)
    cp, sp = math.cos(pitch), math.sin(pitch)
    cy, sy = math.cos(yaw), math.sin(yaw)
    return [
        [cy * cp, cy * sp * sr - sy * cr, cy * sp * cr + sy * sr],
        [sy * cp, sy * sp * sr + cy * cr, sy * sp * cr - cy * sr],
        [-sp, cp * sr, cp * cr],
    ]


def quat_from_rpy(roll: float, pitch: float, yaw: float):
    """Extrinsic XYZ Euler (Wall-X rotation_rpy) -> quaternion [x, y, z, w]."""
    m = mat_from_rpy(roll, pitch, yaw)
    tr = m[0][0] + m[1][1] + m[2][2]
    if tr > 0:
        s = math.sqrt(tr + 1.0) * 2
        w = 0.25 * s
        x = (m[2][1] - m[1][2]) / s
        y = (m[0][2] - m[2][0]) / s
        z = (m[1][0] - m[0][1]) / s
    elif m[0][0] > m[1][1] and m[0][0] > m[2][2]:
        s = math.sqrt(1.0 + m[0][0] - m[1][1] - m[2][2]) * 2
        w = (m[2][1] - m[1][2]) / s
        x = 0.25 * s
        y = (m[0][1] + m[1][0]) / s
        z = (m[0][2] + m[2][0]) / s
    elif m[1][1] > m[2][2]:
        s = math.sqrt(1.0 + m[1][1] - m[0][0] - m[2][2]) * 2
        w = (m[0][2] - m[2][0]) / s
        x = (m[0][1] + m[1][0]) / s
        y = 0.25 * s
        z = (m[1][2] + m[2][1]) / s
    else:
        s = math.sqrt(1.0 + m[2][2] - m[0][0] - m[1][1]) * 2
        w = (m[1][0] - m[0][1]) / s
        x = (m[0][2] + m[2][0]) / s
        y = (m[1][2] + m[2][1]) / s
        z = 0.25 * s
    n = math.sqrt(x * x + y * y + z * z + w * w)
    return [x / n, y / n, z / n, w / n]


def rpy_from_quat(q):
    """Quaternion [x, y, z, w] -> extrinsic XYZ Euler (Wall-X rotation_rpy)."""
    x, y, z, w = q
    n = math.sqrt(x * x + y * y + z * z + w * w)
    x, y, z, w = x / n, y / n, z / n, w / n
    m00 = 1 - 2 * (y * y + z * z)
    m01 = 2 * (x * y - z * w)
    m02 = 2 * (x * z + y * w)
    m10 = 2 * (x * y + z * w)
    m11 = 1 - 2 * (x * x + z * z)
    m12 = 2 * (y * z - x * w)
    m20 = 2 * (x * z - y * w)
    m21 = 2 * (y * z + x * w)
    m22 = 1 - 2 * (x * x + y * y)
    if abs(m20) < 1.0 - 1e-9:
        pitch = math.asin(-m20)
        roll = math.atan2(m21, m22)
        yaw = math.atan2(m10, m00)
    else:  # gimbal lock
        pitch = math.pi / 2 if m20 < 0 else -math.pi / 2
        roll = math.atan2(-m12, m11)
        yaw = 0.0
    return [roll, pitch, yaw]


def slerp(a, b, t: float):
    dot = sum(x * y for x, y in zip(a, b))
    if dot < 0.0:
        b = [-v for v in b]
        dot = -dot
    if dot > 0.9995:
        out = [x + (y - x) * t for x, y in zip(a, b)]
        n = math.sqrt(sum(v * v for v in out))
        return [v / n for v in out]
    theta0 = math.acos(max(-1.0, min(1.0, dot)))
    theta = theta0 * t
    sin0 = math.sin(theta0)
    s0 = math.sin(theta0 - theta) / sin0
    s1 = math.sin(theta) / sin0
    return [a[i] * s0 + b[i] * s1 for i in range(4)]


def quat_angle_between(a, b) -> float:
    dot = abs(sum(x * y for x, y in zip(a, b)))
    dot = max(-1.0, min(1.0, dot))
    return 2.0 * math.acos(dot)


# ---------------------------------------------------------------- helpers
class BridgeError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _res_or_raise(result, what: str):
    ok = bool(getattr(result, "is_success", False))
    if not ok:
        raise BridgeError("sdk_rejected", "%s rejected: %s" % (what, result))
    return result


def _log(line: str):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(os.path.join(STATE_DIR, "bridge.log"), "a", encoding="utf-8") as fh:
            fh.write(time.strftime("%Y-%m-%d %H:%M:%S ") + line + "\n")
    except Exception:
        pass


# ---------------------------------------------------------------- ROS task
ROS_ENV = "source /opt/xr/setup.bash >/dev/null 2>&1; "
TASK_TYPE_SDK = 5
TASK_TYPE_ESTOP = 15
TASK_STATUS_RUNNING = 3


def ros_call(service: str, srv_type: str, body: str, timeout_s: int = 10) -> str:
    """Call a ROS2 service from inside the client container."""
    cmd = (ROS_ENV + "timeout %d ros2 service call %s %s %s"
           % (timeout_s, service, srv_type, shlex.quote(body)))
    try:
        proc = subprocess.run(["bash", "-lc", cmd], capture_output=True, text=True,
                              timeout=timeout_s + 5)
        return (proc.stdout or "") + (proc.stderr or "")
    except subprocess.TimeoutExpired:
        return "TIMEOUT"


def _task_state() -> tuple:
    out = ros_call("/application/request/get_current_task_info",
                   "protocol/srv/GetCurrentTaskInfo", "{}", 8)
    m = re.search(r"TaskInfo\(type=(\d+), status=(\d+)", out)
    if not m:
        return (-1, -1, out)
    return (int(m.group(1)), int(m.group(2)), out)


def _task_operation(body: str) -> bool:
    out = ros_call("/application/request/task_operation",
                   "protocol/srv/TaskOperation", body, 10)
    return "res=True" in out


# ---------------------------------------------------------------- bridge
class Bridge:
    def __init__(self, uri: str):
        self.uri = uri
        self.robot = None
        self.lock = threading.RLock()
        self.control = False
        self.entered_at = None

    # -- lifecycle ---------------------------------------------------
    def connect(self):
        if self.robot is not None:
            return self.robot
        self.robot = x2robot.connect(self.uri, model=MODEL)
        _log("connected %s model=%s" % (self.uri, self.robot.get_robot_model()))
        return self.robot

    def apply_mode(self):
        """Re-assert SDK work mode + end-pose control (vendor may drop it on homing)."""
        r = self.connect()
        with self.lock:
            _res_or_raise(r.system.set_work_mode(RobotModeParam(mode=RobotWorkMode.SDK)),
                          "SetWorkMode(SDK)")
            time.sleep(0.3)
            last = None
            for _ in range(10):
                last = r.robot_control.set_manipulator_control_mode(
                    ManipulatorControlModeParam(mode=ManipulatorControlMode.MANIPULATOR_END_POSE))
                if getattr(last, "is_success", False):
                    break
                time.sleep(0.5)
            _res_or_raise(last, "SetManipulatorControlMode(END_POSE)")
            self.control = True
            _log("mode re-applied")
            return {"work_mode": "SDK", "manipulator_mode": "END_POSE"}

    def ensure_mode(self):
        if not self.control:
            return self.enter()
        try:
            cur = self.robot.robot_control.get_manipulator_control_mode()
            if int(cur.mode) == int(ManipulatorControlMode.MANIPULATOR_END_POSE):
                return {"mode": int(cur.mode), "reapplied": False}
            _log("manipulator mode drifted to %s" % int(cur.mode))
        except Exception as exc:
            _log("get_manipulator_control_mode failed: %r" % (exc,))
        raise BridgeError("mode_changed", "Do not automatically reinitialize control")

    def task_status(self):
        t, s, _raw = _task_state()
        return {"type": t, "status": s}

    def ensure_task(self):
        """The vendor only accepts SetWorkMode(SDK) while a type-5 SDK task runs."""
        t, s, _raw = _task_state()
        if t == TASK_TYPE_SDK and s == TASK_STATUS_RUNNING:
            return {"type": t, "status": s, "started": False}
        if t == TASK_TYPE_ESTOP:
            raise BridgeError("estop", "Emergency stop active")
        if t == TASK_TYPE_SDK:
            _task_operation("{operation_type: 2, task_type: 5, is_from_remote: true}")
            time.sleep(0.3)
        ok = _task_operation(
            "{operation_type: 1, task_type: 5, is_from_remote: true, "
            "task_operation_request: {inference_task_request: {master_arm_mode: 0}}}")
        deadline = time.time() + 6.0
        while time.time() < deadline:
            t, s, _raw = _task_state()
            if t == TASK_TYPE_SDK and s == TASK_STATUS_RUNNING:
                return {"type": t, "status": s, "started": True, "accepted": ok}
            time.sleep(0.2)
        raise BridgeError("task_start_failed",
                          "SDK task did not reach RUNNING (type=%s status=%s accepted=%s)" % (t, s, ok))

    def clear_estop(self, source="ui"):
        src = {"ui": 1, "app": 2}.get(source, 1)
        ok = _task_operation(
            "{operation_type: 2, task_type: 15, is_from_remote: true, "
            "task_operation_request: {emergency_stop_request: {source: %d}}}" % src)
        if not ok:
            raise BridgeError("estop_release_failed",
                              "emergency stop release rejected; hardware e-stop must be released by hand")
        return {"released": True, "source": source}

    def enter(self):
        with self.lock:
            r = self.connect()
            if self.control:
                return {"control": True, "already": True}
            task = self.ensure_task()
            _res_or_raise(r.system.set_work_mode(RobotModeParam(mode=RobotWorkMode.SDK)),
                          "SetWorkMode(SDK)")
            time.sleep(0.4)
            last = None
            for _ in range(10):
                last = r.robot_control.set_manipulator_control_mode(
                    ManipulatorControlModeParam(mode=ManipulatorControlMode.MANIPULATOR_END_POSE))
                if getattr(last, "is_success", False):
                    break
                time.sleep(0.5)
            _res_or_raise(last, "SetManipulatorControlMode(END_POSE)")
            self.control = True
            self.entered_at = time.time()
            _log("control acquired")
            return {"control": True, "already": False, "task": task}

    def release(self):
        with self.lock:
            if self.robot is None:
                return {"control": False}
            try:
                self.robot.system.set_work_mode(RobotModeParam(mode=RobotWorkMode.IDLE))
            except Exception as exc:
                _log("release IDLE failed: %r" % (exc,))
            try:
                _task_operation("{operation_type: 2, task_type: 5, is_from_remote: true}")
            except Exception as exc:
                _log("release task stop failed: %r" % (exc,))
            self.control = False
            _log("control released")
            return {"control": False}

    # -- reads -------------------------------------------------------
    def _arm_state(self, side: str):
        r = self.connect()
        stub = getattr(r, side + "_arm")
        ps = stub.get_end_pose()
        p = ps.pose.position
        q = ps.pose.orientation
        quat = [q.x, q.y, q.z, q.w]
        return {
            "position": [p.x, p.y, p.z],
            "quaternion": quat,
            "rpy": rpy_from_quat(quat),
            "frame": ps.header.frame_id,
            "stamp": {"sec": ps.header.stamp.sec, "nanosec": ps.header.stamp.nanosec},
        }

    def _gripper_state(self, side: str):
        r = self.connect()
        g = getattr(r, side + "_gripper").get_position()
        return {"position": float(g.position)}

    def state(self):
        with self.lock:
            out = {"arms": {}, "grippers": {}, "control": self.control and handoff.current_owner() not in ("VLA", "STOPPED", "FAULT"), "ts": time.time()}
            for side in ("left", "right"):
                out["arms"][side] = self._arm_state(side)
                out["grippers"][side] = self._gripper_state(side)
            return out

    def joints(self):
        with self.lock:
            r = self.connect()
            out = {}
            for side in ("left", "right"):
                js = getattr(r, side + "_arm").get_joint_states()
                out[side] = {"name": list(js.name), "position": list(js.position)}
            return out

    # -- writes ------------------------------------------------------
    def move(self, arm: str, position, rpy=None, quaternion=None, timeout_s=6.0,
             tol_m=0.005, tol_rad=0.03, speed_m_s=0.07, speed_rad_s=0.5):
        """Stream a smooth end-pose ramp; the vendor controller expects a
        continuous SetEndPose stream, not a single far-away target."""
        if arm not in ("left", "right"):
            raise BridgeError("bad_arm", "arm must be left or right")
        if not self.control:
            self.enter()
        self.ensure_mode()
        with self.lock:
            before = self._arm_state(arm)
            if quaternion is None:
                if rpy is None:
                    quat = before["quaternion"]
                else:
                    quat = quat_from_rpy(float(rpy[0]), float(rpy[1]), float(rpy[2]))
            else:
                quat = [float(v) for v in quaternion]
            target = [float(v) for v in position]
            start = list(before["position"])
            delta = math.dist(target, start)
            if delta > MAX_STEP_M:
                raise BridgeError(
                    "step_too_large",
                    "target is %.3f m away (limit %.3f m); move in smaller increments" % (delta, MAX_STEP_M))
            angle = quat_angle_between(quat, before["quaternion"])
            if angle > MAX_STEP_RAD:
                raise BridgeError(
                    "rotation_too_large",
                    "target rotates %.3f rad (limit %.3f rad)" % (angle, MAX_STEP_RAD))

            stub = getattr(self.robot, arm + "_arm")
            duration = max(delta / max(speed_m_s, 1e-3), angle / max(speed_rad_s, 1e-3), 0.25)
            duration = min(duration, timeout_s)
            steps = max(2, int(duration / 0.01))
            started = time.time()

            def _pose(p, q):
                return Pose(position=Point(x=p[0], y=p[1], z=p[2]),
                            orientation=Quaternion(x=q[0], y=q[1], z=q[2], w=q[3]))

            last = None
            for i in range(1, steps + 1):
                u = i / steps
                s = u * u * (3.0 - 2.0 * u)
                p = [a + (b - a) * s for a, b in zip(start, target)]
                q = slerp(before["quaternion"], quat, s)
                last = stub.set_end_pose(_pose(p, q))
                nxt = started + duration * u
                gap = nxt - time.time()
                if gap > 0:
                    time.sleep(gap)
            _res_or_raise(last, "SetEndPose(%s)" % arm)
            final_pose = _pose(target, quat)
            for _ in range(8):
                stub.set_end_pose(final_pose)
                time.sleep(0.02)

            after = before
            stable = 0
            while time.time() - started < timeout_s:
                time.sleep(0.05)
                after = self._arm_state(arm)
                perr = math.dist(after["position"], target)
                aerr = quat_angle_between(after["quaternion"], quat)
                if perr <= tol_m and aerr <= tol_rad:
                    stable += 1
                    if stable >= 3:
                        break
                else:
                    stable = 0
            perr = math.dist(after["position"], target)
            aerr = quat_angle_between(after["quaternion"], quat)
            return {
                "arm": arm,
                "target": {"position": target, "quaternion": quat, "rpy": rpy_from_quat(quat)},
                "start": before,
                "final": after,
                "position_error_m": perr,
                "rotation_error_rad": aerr,
                "reached": perr <= tol_m * 2 and aerr <= tol_rad * 2,
                "elapsed_s": round(time.time() - started, 3),
            }

    def gripper(self, arm: str, position: float):
        if arm not in ("left", "right"):
            raise BridgeError("bad_arm", "arm must be left or right")
        if not self.control:
            self.enter()
        pos = float(position)
        if pos < 0.0 or pos > GRIPPER_MAX:
            raise BridgeError("bad_gripper", "position must be within [0, %.3f]" % GRIPPER_MAX)
        with self.lock:
            before = self._gripper_state(arm)["position"]
            _res_or_raise(getattr(self.robot, arm + "_gripper").set_position(
                GripperPosition(position=pos)), "SetPosition(%s)" % arm)
            time.sleep(0.25)
            after = self._gripper_state(arm)["position"]
            return {"arm": arm, "requested": pos, "before": before, "after": after}

    def hold(self):
        if not self.control:
            self.enter()
        out = {}
        for side in ("left", "right"):
            st = self._arm_state(side)
            out[side] = self.move(side, st["position"], quaternion=st["quaternion"], timeout_s=2.0)
        return out

    def image(self, camera: str, include_b64=True):
        with self.lock:
            r = self.connect()
            table = {
                "head": lambda: r.head_camera.get_rgb_image(),
                "left_wrist": lambda: r.left_arm_camera.get_raw_image(),
                "right_wrist": lambda: r.right_arm_camera.get_raw_image(),
            }
            if camera not in table:
                raise BridgeError("bad_camera", "camera must be head, left_wrist or right_wrist")
            img = table[camera]()
            data = bytes(img.data)
            out = {
                "camera": camera,
                "format": img.format,
                "frame": img.header.frame_id,
                "bytes": len(data),
                "ts": time.time(),
            }
            if include_b64:
                out["jpeg_b64"] = base64.b64encode(data).decode("ascii")
            return out

    def depth_image(self, camera: str = "head"):
        with self.lock:
            r = self.connect()
            table = {
                "head": lambda: r.head_camera.get_depth_image(),
                "left_wrist": lambda: r.left_arm_camera.get_depth_image(),
                "right_wrist": lambda: r.right_arm_camera.get_depth_image(),
            }
            if camera not in table:
                raise BridgeError("bad_camera", "camera must be head, left_wrist or right_wrist")
            img = table[camera]()
            data = bytes(img.data)
            return {"camera": camera, "format": img.format, "frame": img.header.frame_id,
                    "bytes": len(data), "depth_b64": base64.b64encode(data).decode("ascii")}

    def lift(self, position=None, delta=None):
        with self.lock:
            r = self.connect()
            cur = r.lift.get_lift_position()
            now = float(getattr(cur, "position", 0.0))
            target = now if position is None else float(position)
            if delta is not None:
                target = now + float(delta)
            res = r.lift.set_lift_position(type(cur)(position=target))
            return {"before": now, "requested": target, "result": repr(res)}

    def chassis(self, op: str, args: dict):
        with self.lock:
            r = self.connect()
            if op == "status":
                mode = r.chassis.get_control_mode()
                try:
                    rel = r.chassis.get_relative_position()
                    rel_out = [float(getattr(rel, k, 0.0)) for k in ("x", "y", "yaw")]
                except Exception as exc:
                    rel_out = None
                try:
                    glob = r.chassis.get_global_position()
                except Exception:
                    glob = None
                return {"mode": int(getattr(mode, "mode", -1)),
                        "relative": rel_out,
                        "global": None if glob is None else [float(getattr(glob, k, 0.0)) for k in ("x", "y", "yaw")]}
            if op == "odom":
                o = r.chassis.get_odometry()
                p = o.pose.pose.position
                qq = o.pose.pose.orientation
                import math
                yaw = math.atan2(2*(qq.w*qq.z + qq.x*qq.y), 1 - 2*(qq.y*qq.y + qq.z*qq.z))
                return {"x": float(p.x), "y": float(p.y), "yaw": float(yaw)}
            if op == "velocity":
                from x2robot.sdk import ChassisControlMode, ChassisControlModeParam, ChassisVelocity
                import time as _t
                res0 = r.chassis.set_control_mode(ChassisControlModeParam(mode=ChassisControlMode.VELOCITY))
                _t.sleep(0.2)
                wz = float(args.get("wz", 0.0))
                dur = float(args.get("seconds", 0.0))
                r.chassis.set_velocity(ChassisVelocity(vel_x=0.0, vel_y=0.0, vel_yaw=wz))
                _t.sleep(max(0.0, dur))
                r.chassis.set_velocity(ChassisVelocity(vel_x=0.0, vel_y=0.0, vel_yaw=0.0))
                return {"mode_set": repr(res0), "wz": wz, "seconds": dur}
            if op == "set_relative":
                from x2robot.sdk import ChassisControlMode, ChassisControlModeParam
                res = r.chassis.set_control_mode(ChassisControlModeParam(mode=ChassisControlMode.RELATIVE))
                return {"result": repr(res)}
            if op == "zero":
                from x2robot.sdk import ChassisPosition
                res = r.chassis.set_virtual_zero_point(ChassisPosition(x=0.0, y=0.0, yaw=0.0))
                return {"result": repr(res)}
            if op == "rotate":
                from x2robot.sdk import ChassisPosition
                cur = r.chassis.get_relative_position()
                target = ChassisPosition(x=float(getattr(cur, "x", 0.0)), y=float(getattr(cur, "y", 0.0)),
                                         yaw=float(getattr(cur, "yaw", 0.0)) + float(args.get("dyaw", 0.0)))
                res = r.chassis.move_to_relative_position(target)
                return {"from": [float(getattr(cur, k, 0.0)) for k in ("x", "y", "yaw")],
                        "to": [target.x, target.y, target.yaw], "result": repr(res)}
            raise BridgeError("bad_op", "unknown chassis op: %s" % op)

    def home(self):
        with self.lock:
            r = self.connect()
            res = r.robot_control.homing()
            return {"result": repr(res)}

    # -- dispatch ----------------------------------------------------
    def check_sdk(self):
        task = self.task_status()
        if task != {"type": TASK_TYPE_SDK, "status": TASK_STATUS_RUNNING}:
            raise BridgeError("not_armed", "No live SDK task; will not enter or home")
        self.check_end_mode()
        return task

    def check_end_mode(self):
        mode = self.connect().robot_control.get_manipulator_control_mode()
        if int(mode.mode) != int(ManipulatorControlMode.MANIPULATOR_END_POSE):
            raise BridgeError("mode_changed", "Expected SDK end pose mode")

    def prepare_handoff(self, lock):
        # Cold start is explicit and only permitted at the empty neutral pose.
        if self.task_status() != {"type": 0, "status": 1}:
            raise BridgeError("not_idle", "Expected idle task")
        s = handoff.verify_still(self.state)["state"]
        if any(math.hypot(*a["position"]) > .01 or math.hypot(*a["rpy"]) > .08
               for a in s["arms"].values()):
            raise BridgeError("not_neutral", "Prepare only at neutral, empty-handed")
        r = self.connect()
        handoff.mark(lock, "FAULT", None)
        _res_or_raise(r.system.set_work_mode(RobotModeParam(mode=RobotWorkMode.SDK)), "SDK")
        if self.task_status() != {"type": 5, "status": 3}:
            raise BridgeError("not_ready", "SDK task not running")
        _res_or_raise(r.robot_control.set_manipulator_control_mode(
            ManipulatorControlModeParam(mode=ManipulatorControlMode.MANIPULATOR_END_POSE)), "end pose")
        return self.adopt(lock, None)

    def adopt(self, lock, sid):
        # No SetWorkMode, task start, reset, gripper command or movement here.
        task = self.check_sdk()
        result = handoff.verify_still(self.state)
        self.control = True
        self.entered_at = time.time()
        result["state"]["control"] = True
        handoff.mark(lock, "SDK", sid)
        return dict(result, owner="SDK", task=task, session_id=sid, motion_stopped=True)

    def dispatch(self, cmd: str, args: dict):
        if cmd in {"get_state", "get_joints", "image", "depth_image", "task_status", "ping"}:
            return self._dispatch(cmd, args)
        try:
            with self.lock, handoff.exclusive() as lock:
                rec = handoff.record(lock)
                owner = rec["owner"]
                if cmd == "takeover":
                    if owner != "STOPPED" or not args.get("session_id") or rec["session_id"] != args["session_id"]:
                        raise BridgeError("stale_session", "Expected last cleanly stopped VLA session")
                    return self.adopt(lock, args["session_id"])
                if owner in {"FAULT", "VLA"}:
                    raise BridgeError("unconfirmed", "Previous session unresolved")
                if cmd == "vla_preflight":
                    task = self.task_status()
                    if task == {"type": 5, "status": 3}:
                        self.check_end_mode()
                    elif task != {"type": 0, "status": 1} or owner == "SDK":
                        raise BridgeError("bad_task", "Unexpected task before VLA")
                    handoff.verify_still(self.state)
                    return {"task": task, "owner": owner}
                if cmd == "prepare_handoff" and owner == "IDLE":
                    return self.prepare_handoff(lock)
                if owner == "STOPPED":
                    raise BridgeError("takeover_required", "Call ex001_takeover first")
                if owner == "SDK":
                    if cmd not in {"move_arm", "set_gripper", "hold", "release_control"}:
                        raise BridgeError("managed", "Only arm and gripper writes during handoff")
                    if rec.get("session_id") != args.get("_session"):
                        raise BridgeError("stale_session", "SDK session mismatch")
                    self.check_sdk()
                    self.control = True
                    if cmd == "release_control":
                        raise BridgeError("managed", "Release can drop payload; use managed VLA restart")
                if cmd == "prepare_handoff":
                    raise BridgeError("already_managed", "Already in handoff mode")
                return self._dispatch(cmd, args)
        except BlockingIOError:
            raise BridgeError("busy", "Another process owns motion control")

    def _dispatch(self, cmd: str, args: dict):
        if cmd == "ping":
            return {"pong": True, "control": self.control, "uri": self.uri}
        if cmd == "enter_control":
            return self.enter()
        if cmd == "release_control":
            return self.release()
        if cmd == "get_state":
            return self.state()
        if cmd == "get_joints":
            return self.joints()
        if cmd == "move_arm":
            return self.move(args["arm"], args["position"], rpy=args.get("rpy"),
                             quaternion=args.get("quaternion"),
                             timeout_s=float(args.get("timeout_s", 5.0)),
                             speed_m_s=min(0.07, max(0.01, float(args.get("speed_m_s", 0.07)))))
        if cmd == "set_gripper":
            return self.gripper(args["arm"], args["position"])
        if cmd == "hold":
            return self.hold()
        if cmd == "apply_mode":
            return self.apply_mode()
        if cmd == "task_status":
            return self.task_status()
        if cmd == "clear_estop":
            return self.clear_estop(args.get("source", "ui"))
        if cmd == "image":
            return self.image(args.get("camera", "head"), bool(args.get("include_b64", True)))
        if cmd == "home":
            return self.home()
        if cmd == "chassis":
            return self.chassis(args.get("op", "status"), args)
        if cmd == "lift":
            return self.lift(args.get("position"), args.get("delta"))
        if cmd == "depth_image":
            return self.depth_image(args.get("camera", "head"))
        raise BridgeError("unknown_command", "unknown command: %s" % cmd)


# ---------------------------------------------------------------- servers
def handle_line(bridge: Bridge, line: str) -> str:
    rid = None
    try:
        req = json.loads(line)
        rid = req.get("id")
        result = bridge.dispatch(req.get("cmd", ""), req.get("args") or {})
        return json.dumps({"id": rid, "ok": True, "result": result})
    except BridgeError as exc:
        return json.dumps({"id": rid, "ok": False, "error": {"code": exc.code, "message": exc.message}})
    except Exception as exc:  # noqa: BLE001
        _log("exception: %r\n%s" % (exc, traceback.format_exc()))
        return json.dumps({"id": rid, "ok": False,
                           "error": {"code": "internal", "message": "%s: %s" % (type(exc).__name__, exc)}})


def serve_stdio(bridge: Bridge, out=None):
    out = out or sys.stdout
    out.write(json.dumps({"event": "ready", "transport": "stdio", "uri": bridge.uri}) + "\n")
    out.flush()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        out.write(handle_line(bridge, line) + "\n")
        out.flush()


def serve_tcp(bridge: Bridge, host: str, port: int):
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((host, port))
    srv.listen(4)
    _log("tcp listening %s:%d" % (host, port))
    while True:
        conn, addr = srv.accept()
        _log("tcp client %s" % (addr,))
        threading.Thread(target=_tcp_client, args=(bridge, conn), daemon=True).start()


def _tcp_client(bridge: Bridge, conn: socket.socket):
    f = conn.makefile("rwb")
    try:
        f.write((json.dumps({"event": "ready", "transport": "tcp", "uri": bridge.uri}) + "\n").encode())
        f.flush()
        while True:
            line = f.readline()
            if not line:
                break
            out = handle_line(bridge, line.decode("utf-8", "replace").strip())
            f.write((out + "\n").encode())
            f.flush()
    except Exception as exc:  # noqa: BLE001
        _log("tcp client error: %r" % (exc,))
    finally:
        try:
            conn.close()
        except Exception:
            pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--uri", default=DEFAULT_URI)
    ap.add_argument("--stdio", action="store_true")
    ap.add_argument("--listen", default="")
    ap.add_argument("--release-on-exit", action="store_true")
    args = ap.parse_args()
    bridge = Bridge(args.uri)

    def _stop(signum, frame):
        if args.release_on_exit:
            try:
                bridge.release()
            except Exception:
                pass
        _log("exit signal %s" % signum)
        sys.exit(0)

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    if args.listen:
        host, _, port = args.listen.rpartition(":")
        serve_tcp(bridge, host or "127.0.0.1", int(port))
    else:
        # The vendor SDK prints banners on stdout; keep stdout clean for JSONL.
        out = sys.stdout
        sys.stdout = sys.stderr
        serve_stdio(bridge, out)


if __name__ == "__main__":
    main()