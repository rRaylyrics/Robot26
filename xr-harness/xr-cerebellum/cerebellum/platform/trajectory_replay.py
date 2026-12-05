"""Platform-owned measured trajectories and replay over the public System0 API.

This module never reads robot files or imports a hardware controller. Points are
GetState observations, not inferred actions or claims about issued commands.
One capture is pinned to one task/address. Replay uses short ExecuteActionChunk
requests; System0 continues to own interpolation, guards and cancellation.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
import threading
import time
import uuid

import grpc

from cerebellum_robot.robot_rpc import RobotRpc
from cerebellum_robot.vla import _quaternion_to_euler_xyz


EE_LAYOUT = "left_xyz_rpy_gripper,right_xyz_rpy_gripper"
JOINT_LAYOUT = "left_joint6_gripper,right_joint6_gripper"
LAYOUTS = {EE_LAYOUT, JOINT_LAYOUT}
REPLAY_COMMAND_POSITION_M = .03
REPLAY_COMMAND_ROTATION_RAD = .18
REPLAY_COMMAND_JOINT_RAD = .12
REPLAY_COMMAND_STEPS = 20
REPLAY_CONTROL_DT_S = .04
REPLAY_REACHED_POSITION_M = .012
REPLAY_REACHED_ROTATION_RAD = .10
REPLAY_REACHED_JOINT_RAD = .06


def _range(value, label):
    if (not isinstance(value, (list, tuple)) or len(value) != 2
            or any(isinstance(item, bool) or not isinstance(item, (int, float))
                   or not math.isfinite(float(item)) for item in value)
            or float(value[0]) >= float(value[1])):
        raise ValueError(f"invalid {label} gripper range")
    return float(value[0]), float(value[1])



def native_replay_contract(descriptor):
    """Resolve the exact measured-state and short-trajectory ABI used by replay."""
    if descriptor.get("rpc_service") != "rap.v3.RAP":
        return None
    from cerebellum_robot.rap_arm_mapping import command_pose_field, role_caps

    groups = role_caps(descriptor, "slave")
    states = groups.get(("state", "state"), {})
    commands = groups.get(("action", "follow_trajectory"), {})
    if not all(states.get(side) and commands.get(side) for side in ("left", "right")):
        return None
    robot_ids = {d["instance_id"] for d in descriptor.get("rap_devices", [])
                 if d.get("type") == "robot"}
    stops = [cap for cap in descriptor.get("rap_capabilities", [])
             if cap["instance_id"] in robot_ids and cap.get("capability") == "stop"
             and cap.get("definition", {}).get("access") == "write"]
    if len(stops) != 1 or not stops[0].get("binding_digest"):
        return None

    target_group = {cap["instance_id"] for cap in commands.values()}
    bounds = []
    fields = {"steps", "control_dt_s", "interpolation", "interpolation_mode", "completion"}
    for side in ("left", "right"):
        state, command = states[side], commands[side]
        read, write = state["definition"], command["definition"]
        measured, target = read.get("semantics", {}), write.get("semantics", {})
        input_schema = write.get("input", {})
        props = input_schema.get("properties", {})
        outputs = read.get("output", {}).get("properties", {})

        def accepts(field, value):
            spec = props.get(field, {})
            return spec.get("minimum", value) <= value <= spec.get("maximum", value)

        try:
            pose_field = command_pose_field(state, command)
            pose = outputs.get(pose_field, {})
            steps = props.get("steps", {})
            row = steps.get("items", {})
            if (read.get("access") != "read" or write.get("access") != "write"
                    or not state.get("binding_digest") or not command.get("binding_digest")
                    or not measured.get("reference_frame")
                    or measured["reference_frame"] != target.get("reference_frame")
                    or measured.get("position_unit") != "m" or target.get("position_unit") != "m"
                    or measured.get("pose_format") != "xyz_xyzw"
                    or target.get("layout") != "xyz_rpy_gripper" or target.get("angle_unit") != "rad"
                    or target.get("gripper_unit") not in ("rad", "normalized_0_1")
                    or target["gripper_unit"] != measured.get("gripper_unit")
                    or pose.get("minItems") != 7 or pose.get("maxItems") != 7
                    or outputs.get("gripper", {}).get("type") != "number"
                    or measured.get("max_rate_hz", 0) < 20
                    or not (target.get("synchronous_targets") or any(
                        set(group) == target_group for group in target.get("target_groups", [])))
                    or not fields <= props.keys() or set(input_schema.get("required", ())) - fields
                    or steps.get("minItems", 1) > 1
                    or steps.get("maxItems", 0) < REPLAY_COMMAND_STEPS
                    or row.get("minItems") != 7 or row.get("maxItems") != 7
                    or not accepts("control_dt_s", REPLAY_CONTROL_DT_S)
                    or not accepts("interpolation", 1)
                    or "linear" not in props["interpolation_mode"].get("enum", ())
                    or "commands_sent" not in props["completion"].get("enum", ())):
                return None
            feedback = _range(measured.get("gripper_range"), "state")
            writable = _range(target.get("gripper_range"), "action")
            if (measured.get("gripper_semantics") == "opening; 0=closed, maximum=open"
                    and feedback[0] == 0):
                # The declared command envelope can include closing preload.
                # Accept that measured overshoot, but replay physical opening
                # within both ranges so a noisy zero cannot produce preload.
                measured_range = (min(feedback[0], writable[0]), max(feedback[1], writable[1]))
                command_range = (max(feedback[0], writable[0]), min(feedback[1], writable[1]))
                _range(command_range, "replay command")
                bounds.append((measured_range, command_range))
            else:
                bounds.append((feedback, writable))
        except (TypeError, ValueError):
            return None
    if bounds[0] != bounds[1]:
        return None
    measured_range, action_range = bounds[0]
    return {"action_layout": EE_LAYOUT, "stream_state_available": True,
            "state_gripper_range": list(measured_range),
            "action_gripper_range": list(action_range)}

def state_point(state, layout, now_ms=None, *, state_gripper_range=(0, 1),
                action_gripper_range=(0, 1)):
    """Validate feedback before allowing it to become a motion target."""
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    stamp = int(state.get("timestamp_unix_ms") or 0)
    if state.get("error") or not 0 <= now_ms - stamp <= 2000:
        raise ValueError("trajectory requires fresh, error-free System0 state")
    if layout not in LAYOUTS:
        raise ValueError("unsupported trajectory action layout")
    state_low, state_high = _range(state_gripper_range, "state")
    action_low, action_high = _range(action_gripper_range, "action")
    actions, poses, grippers, measured_grippers = [], [], [], []
    for side in ("left", "right"):
        arm = state[side]
        pose = list(arm["end_pose"])
        gripper = float(arm["gripper"])
        if len(pose) != 7 or not state_low <= gripper <= state_high:
            raise ValueError("invalid pose or gripper feedback outside the System0 range")
        measured_grippers.append(gripper)
        # A physical endpoint can report a small overshoot beyond the accepted
        # command range. Describe bounds that feedback separately; replay the
        # nearest legal target instead of rejecting a valid measured state.
        gripper = min(action_high, max(action_low, gripper))
        norm = math.sqrt(sum(float(v) ** 2 for v in pose[3:]))
        if norm < 1e-8:
            raise ValueError("invalid feedback quaternion")
        pose[3:] = [float(v) / norm for v in pose[3:]]
        if layout == EE_LAYOUT:
            values = pose[:3] + _quaternion_to_euler_xyz(pose[3:])
        else:
            values = list(arm["joints_pos"][:6])
            if len(values) != 6:
                raise ValueError("joint14 requires six joints per arm")
        actions.extend(values + [gripper])
        poses.append(pose)
        grippers.append(gripper)
    if not all(math.isfinite(float(v)) for v in actions + poses[0] + poses[1]):
        raise ValueError("non-finite trajectory feedback")
    return {"timestamp_unix_ms": stamp, "actions": actions,
            "left_pose": poses[0], "right_pose": poses[1],
            "left_gripper": grippers[0], "right_gripper": grippers[1],
            "left_gripper_measured": measured_grippers[0],
            "right_gripper_measured": measured_grippers[1],
            "source": "measured_state", "action_layout": layout}


def interpolate(points, cursor, layout):
    index = min(len(points) - 1, max(0, int(cursor)))
    a = points[index]["actions"]
    b = points[min(index + 1, len(points) - 1)]["actions"]
    alpha = max(0.0, min(1.0, cursor - index))
    result = []
    for dim, (low, high) in enumerate(zip(a, b)):
        delta = high - low
        # Euler wrap must not turn a small crossing at pi into a full rotation.
        if layout == EE_LAYOUT and dim in (3, 4, 5, 10, 11, 12):
            delta = (delta + math.pi) % (2 * math.pi) - math.pi
        result.append(low + alpha * delta)
    return result


def replay_action_chunk(points, start_cursor, end_cursor, layout):
    """Sample the measured path instead of jumping straight to its endpoint."""
    return [
        interpolate(
            points,
            start_cursor + (end_cursor - start_cursor) * step / REPLAY_COMMAND_STEPS,
            layout,
        )
        for step in range(1, REPLAY_COMMAND_STEPS + 1)
    ]


def _wrapped_distance(values, reference):
    return math.sqrt(sum(
        ((float(value) - float(origin) + math.pi) % (2 * math.pi) - math.pi) ** 2
        for value, origin in zip(values, reference)
    ))


def replay_target_errors(target, feedback, layout):
    """Largest per-arm target error against fresh physical feedback."""
    if layout == EE_LAYOUT:
        position = max(
            math.dist(target[offset:offset + 3], feedback[offset:offset + 3])
            for offset in (0, 7)
        )
        rotation = max(
            _wrapped_distance(target[offset + 3:offset + 6],
                              feedback[offset + 3:offset + 6])
            for offset in (0, 7)
        )
        return position, rotation
    joint = max(
        abs((float(target[index]) - float(feedback[index]) + math.pi)
            % (2 * math.pi) - math.pi)
        for index in (*range(6), *range(7, 13))
    )
    return 0.0, joint


def bounded_replay_cursor(points, cursor, desired, feedback, layout):
    """Bound every command transition, starting at fresh physical feedback."""
    def allowed(candidate):
        reference = feedback
        for target in replay_action_chunk(points, cursor, candidate, layout):
            primary, angular = replay_target_errors(target, reference, layout)
            if layout == EE_LAYOUT:
                if (primary > REPLAY_COMMAND_POSITION_M
                        or angular > REPLAY_COMMAND_ROTATION_RAD):
                    return False
            elif angular > REPLAY_COMMAND_JOINT_RAD:
                return False
            reference = target
        return True

    if allowed(desired):
        return desired
    low, high, best = 0.0, 1.0, cursor
    for _ in range(14):
        fraction = (low + high) / 2
        candidate = cursor + (desired - cursor) * fraction
        if allowed(candidate):
            best, low = candidate, fraction
        else:
            high = fraction
    return best


def align_replay_cursor(points, start, end, feedback, layout):
    """Project fresh feedback onto only the path section just commanded.

    Sampling at quarter-index resolution keeps the cursor tied to physical
    progress without allowing a repeated pose elsewhere in the recording to
    jump time. Equal-score stationary samples prefer the commanded endpoint so
    replay still advances through periods where the robot did not move.
    """
    distance = abs(end - start)
    samples = max(1, int(math.ceil(distance * 4)))
    best_cursor, best_key = start, None
    for step in range(samples + 1):
        fraction = step / samples
        candidate = start + (end - start) * fraction
        primary, angular = replay_target_errors(
            interpolate(points, candidate, layout), feedback, layout)
        score = primary + .1 * angular if layout == EE_LAYOUT else angular
        key = (score, -fraction)
        if best_key is None or key < best_key:
            best_cursor, best_key = candidate, key
    return best_cursor


def replay_target_reached(target, feedback, layout):
    primary, angular = replay_target_errors(target, feedback, layout)
    if layout == EE_LAYOUT:
        return (primary <= REPLAY_REACHED_POSITION_M
                and angular <= REPLAY_REACHED_ROTATION_RAD)
    return angular <= REPLAY_REACHED_JOINT_RAD


class Trajectory:
    def __init__(self, task_id, address, layout, directory, *, client=None, sample_hz=20,
                 stream_state_available=False, state_gripper_range=(0, 1),
                 action_gripper_range=(0, 1), execution_source=None):
        if layout not in LAYOUTS:
            raise ValueError("unsupported trajectory action layout")
        self.task_id, self.address, self.layout = task_id, address, layout
        self.capture_id = uuid.uuid4().hex
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.execution_source = execution_source
        self.client = client or RobotRpc(address, timeout_s=1, motion_timeout_s=3,
                                        vla_log_path="", vla_profile={}, vla_transport_name="",
                                        action_model_rap_address="", action_model_id="",
                                        command_pose_feedback=layout == EE_LAYOUT)
        self.period = 1 / max(1, min(50, float(sample_hz)))
        self.stream_state_available = stream_state_available
        self.state_gripper_range = _range(state_gripper_range, "state")
        self.action_gripper_range = _range(action_gripper_range, "action")
        self.lock = threading.RLock()
        self.points = []
        self.snapshot = ()
        self.cursor = 0.0
        self.axis = 0.0
        self.axis_at = 0.0
        self.speed = 0.0
        self.error = ""
        self.sample_errors = 0
        self.generation = 0
        self.replaying = False
        self.stop_capture = threading.Event()
        self.stop_replay = threading.Event()
        self.worker = None
        self.capture_worker = None
        self.follow_before = None
        self.restore_follow = None
        self.control = None

    def _write(self, filename, record):
        with (self.directory / filename).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n")

    def _append(self, point):
        if self.points and point["timestamp_unix_ms"] <= self.points[-1]["timestamp_unix_ms"]:
            return
        point = {**point, "index": len(self.points)}
        self._write("measured_trajectory.jsonl", point)
        self.points.append(point)
        # Bound live history; the complete measured history remains in this task's file.
        if len(self.points) > 108000:
            del self.points[:3000]

    def start_capture(self):
        def append_state(state):
            point = state_point(
                state, self.layout,
                state_gripper_range=self.state_gripper_range,
                action_gripper_range=self.action_gripper_range,
            )
            with self.lock:
                if not self.replaying and not self.stop_capture.is_set():
                    self._append(point)
                    self.error = ""

        def run():
            while not self.stop_capture.is_set():
                started = time.monotonic()
                received = False
                try:
                    if self.stream_state_available:
                        # Bounded stream lifetime also bounds shutdown and a silent
                        # broken connection. Never silently poll after a stream error.
                        stream = self.client.stream_state(min(20, 1 / self.period), timeout_s=1)
                        try:
                            for state in stream:
                                received = True
                                if self.stop_capture.is_set():
                                    break
                                append_state(state)
                        finally:
                            stream.close()
                        if not self.stop_capture.is_set():
                            self.stop_capture.wait(.2)
                        continue
                    with self.lock:
                        sample = not self.replaying
                    if sample:
                        append_state(self.client.get_state())
                except TimeoutError as exc:
                    # Managed streams use a local deadline, unlike the direct
                    # gRPC path below. A bounded window that delivered state
                    # completed normally; do not poison replay/handoff status.
                    if self.stream_state_available and received:
                        continue
                    with self.lock:
                        self.sample_errors += 1
                        self.error = str(exc)
                    self.stop_capture.wait(.2)
                except grpc.RpcError as exc:
                    if exc.code() == grpc.StatusCode.DEADLINE_EXCEEDED:
                        continue
                    with self.lock:
                        self.sample_errors += 1
                        self.error = str(exc)
                    self.stop_capture.wait(.2)
                except Exception as exc:
                    with self.lock:
                        self.sample_errors += 1
                        self.error = str(exc)
                self.stop_capture.wait(max(0, self.period - (time.monotonic() - started)))
        self.capture_worker = threading.Thread(target=run, name=f"trajectory-{self.task_id}", daemon=True)
        self.capture_worker.start()

    def status(self):
        with self.lock:
            total = len(self.snapshot) if self.replaying else len(self.points)
            return {"ok": not bool(self.error), "active": self.replaying,
                    "cursor_index": self.cursor, "cursor_total": total,
                    "cursor_fraction": self.cursor / max(1, total - 1),
                    "axis": self.axis, "direction": "forward" if self.axis > .05 else
                    "backward" if self.axis < -.05 else "hold", "speed": self.speed,
                    "at_earliest": self.cursor <= 1e-6,
                    "at_latest": self.cursor >= total - 1 - 1e-6,
                    "trajectory_point_count": total, "trajectory_generation": self.generation,
                    "trajectory_source": "measured_state", "error": self.error}

    def start_replay(self, start_index=-1, max_speed_ratio=3, *, control=None):
        speed = float(max_speed_ratio)
        if not math.isfinite(speed) or not .2 <= speed <= 8:
            raise ValueError("replay speed ratio must be in [0.2, 8]")
        with self.lock:
            if self.replaying or self.control is not None or self.stop_capture.is_set():
                raise RuntimeError("trajectory is replaying or closed")
            # Freeze before GetState, so a capture RPC racing this call cannot
            # append a sample after the final hold anchor.
            self.replaying = True
        try:
            self.control = control
            if control is not None:
                addresses = {self.address}
                follow = self.client.follow_config
                if follow: addresses.update((follow['source'], follow['destination']))
                control.acquire(addresses)
            anchor = state_point(
                self.client.get_state(), self.layout,
                state_gripper_range=self.state_gripper_range,
                action_gripper_range=self.action_gripper_range,
            )
            with self.lock:
                self._append(anchor)
                if len(self.points) < 2:
                    raise RuntimeError("no measured trajectory available yet")
                # Missing feedback is not a license to shortcut an unknown path.
                if any(b["timestamp_unix_ms"] - a["timestamp_unix_ms"] > 500
                       and not b.get("branch_anchor")
                       for a, b in zip(self.points, self.points[1:])):
                    raise RuntimeError("measured trajectory contains a feedback gap over 500ms")
                self.snapshot = tuple(self.points)
                self.cursor = float(len(self.snapshot) - 1 if start_index < 0 else
                                    min(start_index, len(self.snapshot) - 1))
                self.axis = self.speed = 0.0
                self.error = ""
                self.stop_replay.clear()
                self.worker = threading.Thread(target=self._run_replay, args=(speed,),
                                               name=f"replay-{self.task_id}", daemon=True)
                self.worker.start()
                return self.status()
        except BaseException:
            with self.lock:
                self.replaying = False
            if self.control is not None:
                self.control.close()
                self.control = None
            raise

    def update(self, axis):
        axis = float(axis)
        if not math.isfinite(axis) or abs(axis) > 1:
            raise ValueError("axis must be finite and in [-1, 1]")
        with self.lock:
            if not self.replaying:
                raise RuntimeError("replay is not active")
            self.axis, self.axis_at = axis, time.monotonic()
            return self.status()

    def _input(self):
        with self.lock:
            if time.monotonic() - self.axis_at > .30:
                self.axis = 0.0
            return self.axis

    def _run_replay(self, maximum):
        direction, direction_at = 0, time.monotonic()
        last_tick = direction_at
        with self.lock:
            # start_replay appends fresh physical feedback as the final anchor.
            feedback = list(self.snapshot[-1]["actions"])
        try:
            while not self.stop_replay.is_set():
                axis = self._input()
                sign = 1 if axis > .05 else -1 if axis < -.05 else 0
                if not sign:
                    direction = 0
                    self.speed = 0.0
                    last_tick = time.monotonic()
                    self.stop_replay.wait(.01)
                    continue
                now = time.monotonic()
                elapsed = max(
                    REPLAY_COMMAND_STEPS * REPLAY_CONTROL_DT_S,
                    min(1.0, now - last_tick),
                )
                last_tick = now
                if sign != direction:
                    direction, direction_at = sign, now
                speed = (.2 + (maximum - .2) * min(1, (now - direction_at) / 2) ** 1.7) * abs(axis)
                with self.lock:
                    index = min(len(self.snapshot) - 2, max(0, int(self.cursor)))
                    point_dt = (self.period if self.snapshot[index + 1].get("branch_anchor") else
                                max(.001, (self.snapshot[index + 1]["timestamp_unix_ms"] -
                                           self.snapshot[index]["timestamp_unix_ms"]) / 1000))
                    desired_cursor = max(0, min(
                        len(self.snapshot) - 1,
                        self.cursor + sign * speed * elapsed / point_dt))
                    next_cursor = bounded_replay_cursor(
                        self.snapshot, self.cursor, desired_cursor,
                        feedback, self.layout)
                    targets = replay_action_chunk(
                        self.snapshot, self.cursor, next_cursor, self.layout)
                    self.speed = speed

                def preempt():
                    current = self._input()
                    if self.stop_replay.is_set() or current * sign <= .05:
                        return "platform_replay_input_changed"
                    return None

                # Replay a short sampled section of the measured path inside
                # one standard action RPC.  Jumping directly to one endpoint
                # makes Desktop's Cartesian filter approach the target very
                # slowly in reverse; the original intermediate poses preserve
                # the reachable IK branch and keep control ownership continuous.
                # preempt_check still cancels on neutral, reversal, or shutdown.
                result = self.client.execute_action_chunk(
                    targets,
                    instruction="platform measured-trajectory replay",
                    control_dt_s=REPLAY_CONTROL_DT_S,
                    interpolation=1, interpolation_mode="linear",
                    skip_endpoint_convergence=True,
                    preempt_check=preempt, preempt_poll_s=.01)
                final_state = result.get("final_state") or self.client.get_state()
                feedback = state_point(
                    final_state, self.layout,
                    state_gripper_range=self.state_gripper_range,
                    action_gripper_range=self.action_gripper_range,
                )["actions"]
                # The public cursor reports physical replay progress.  Even a
                # cancelled chunk may have executed several rows, so always
                # project fresh feedback onto the exact measured span that was
                # offered to System0 instead of advertising its endpoint early.
                aligned_cursor = align_replay_cursor(
                    self.snapshot, self.cursor, next_cursor,
                    feedback, self.layout)
                with self.lock:
                    self.cursor = aligned_cursor
                # Some adapters return immediately. Never turn network speed
                # into replay speed or flood their command ingress.
                self.stop_replay.wait(max(
                    0, REPLAY_CONTROL_DT_S - (time.monotonic() - now)))
        except BaseException as exc:
            with self.lock:
                self.error = f"{type(exc).__name__}: {exc}"
                # The worker is the only owner that can advance the cursor.
                # Do not keep advertising an active replay after it exits:
                # callers would continue accepting axis input while no motion
                # could occur.
                self.replaying = False
                self.axis = 0.0
            # Failed RPCs must not leave an unowned action running remotely.
            try:
                self.client.safe_stop("platform replay failed")
            except Exception as stop_error:
                with self.lock:
                    self.error += f"; stop failed: {stop_error}"
        finally:
            with self.lock:
                self.speed = 0.0

    def finish_replay(self, reason):
        self.stop_replay.set()
        worker = self.worker
        if worker is not None:
            worker.join(timeout=4)
            if worker.is_alive():
                raise RuntimeError("replay is still stopping; control was not released")
        with self.lock:
            if self.replaying:
                state = self.client.get_state()
                if state.get("busy"):
                    raise RuntimeError("System0 is still busy; replay control was not released")
                # Anchor the branch at actual feedback, not at an assumed reached target.
                anchor = {**state_point(
                    state, self.layout,
                    state_gripper_range=self.state_gripper_range,
                    action_gripper_range=self.action_gripper_range,
                ), "branch_anchor": True}
                # Do not mutate branch history until ownership release is
                # confirmed; a failed stop may be retried without duplicating it.
                if self.control is not None:
                    self.control.close()
                    self.control = None
                suffix = self.points[int(self.cursor) + 1:]
                self._write("trajectory_branches.jsonl", {
                    "generation": self.generation, "cursor_index": self.cursor,
                    "source": "measured_state", "reason": reason, "points": suffix})
                self.points = self.points[:int(self.cursor) + 1]
                self._append(anchor)
                self.generation += 1
            if self.control is not None:
                self.control.close()
                self.control = None
            self.replaying = False
            self.axis = self.speed = 0.0
            return self.status()

    def close(self):
        self.stop_capture.set()
        self.finish_replay("task_finished")
        if self.capture_worker is not None:
            self.capture_worker.join(timeout=2)
            if self.capture_worker.is_alive():
                raise RuntimeError("trajectory sampler is still stopping")
        if self.restore_follow is not None:
            self.restore_follow()
            self.restore_follow = None
        self.client.close()


_lock = threading.Lock()
_tasks = {}


def begin(task_id, address, layout, directory, *, stream_state_available=False,
          state_gripper_range=(0, 1), action_gripper_range=(0, 1), execution_source=None):
    with _lock:
        if task_id in _tasks:
            raise RuntimeError("trajectory task is already active")
        trajectory = Trajectory(task_id, address, layout, directory,
                                stream_state_available=stream_state_available,
                                state_gripper_range=state_gripper_range,
                                action_gripper_range=action_gripper_range,
                                execution_source=execution_source)
        _tasks[task_id] = trajectory
    try:
        trajectory.start_capture()
    except BaseException:
        trajectory.close()
        with _lock:
            if _tasks.get(task_id) is trajectory:
                _tasks.pop(task_id, None)
        raise
    return trajectory


def get(task_id):
    with _lock:
        if task_id not in _tasks:
            raise RuntimeError("no platform trajectory capture for this task")
        return _tasks[task_id]


def finish(task_id, capture_id=None):
    with _lock:
        trajectory = _tasks.get(task_id)
        if trajectory is not None and capture_id is not None and trajectory.capture_id != capture_id:
            return  # A delayed finalizer from an older run cannot close its replacement.
    if trajectory is not None:
        trajectory.close()
        with _lock:
            if _tasks.get(task_id) is trajectory:
                _tasks.pop(task_id, None)


def is_busy(address=None):
    """A failed handoff must block new writers, even after the run UI closes."""
    with _lock:
        return any((address is None or task.address == address) and
                   (task.replaying or task.control is not None or (task.worker is not None and task.worker.is_alive()))
                   for task in _tasks.values())
