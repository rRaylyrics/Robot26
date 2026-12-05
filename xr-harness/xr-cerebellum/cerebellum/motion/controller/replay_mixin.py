#!/usr/bin/env python3
"""回放车道（ReplayMixin）：轨迹回放会话、跟随与预览。

从 motion/controller.py（2026-09 拆分）平移：方法体逐行未改，只换了宿主 mixin。ActionController 在 action_mixin.py 里按 MRO 组合这些 mixin，运行期仍是同一个类。观察缓存、回放会话状态机、回放跟随/流式与预览同组；它们是只重演动作、不改任务的一条完整车道，与动作执行（action_mixin）互不依赖。
"""

from .core import *  # noqa: F401,F403

import math
import time

from backend import RobotBackend, RobotStateData
from motion_math import (  # noqa: F401  纯几何/插值工具
    _clip, _distance, _euler_xyz_to_quat, _quat_angle, _quat_nlerp,
    _quat_normalize, _quat_to_euler_xyz, _quat_to_rotation_matrix,
    _smootherstep, _transform_point)
from replay import CommandTrajectory, ReplayStore, TrajectoryPoint

class ReplayMixin:
    """回放会话/跟随/预览（原 controller.py 516-1212 段）。"""

    @staticmethod
    def _camera_totals_delta(current: dict, baseline: dict | None) -> dict:
        """将 motion 进程累计的 camera-hub 台账换算成本次录制增量。

        `pushed` 从进程启动起只增不减，而 recording_status.buffered_s 是单个
        run 的时长。直接相除会把服务启动前的帧算进当前 run，产生数千 fps 的
        假告警。
        """
        if not isinstance(current, dict) or not isinstance(baseline, dict):
            return current
        out = dict(current)
        current_streams = current.get("streams")
        baseline_streams = baseline.get("streams")
        if isinstance(current_streams, dict) and isinstance(baseline_streams, dict):
            streams = {}
            for name, row in current_streams.items():
                item = dict(row) if isinstance(row, dict) else {}
                before = baseline_streams.get(name)
                before_n = before.get("pushed", 0) if isinstance(before, dict) else 0
                try:
                    item["pushed"] = max(0, int(item.get("pushed", 0)) - int(before_n))
                except (TypeError, ValueError):
                    pass
                streams[name] = item
            out["streams"] = streams
        for key in ("selects", "memo_hits", "waits", "callback_count",
                    "callback_ms", "callback_bytes"):
            if key not in current:
                continue
            try:
                value = float(current[key]) - float(baseline.get(key, 0))
                out[key] = (round(max(0.0, value), 3)
                            if key == "callback_ms"
                            else int(max(0, value)))
            except (TypeError, ValueError):
                pass
        return out

    def _obs_lock(self, key: str) -> threading.Lock:
        """Per-key producer lock（归因见 ActionController.__init__ 的注记）。"""
        with self._obs_cache_mutex:
            lock = self._obs_cache_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._obs_cache_locks[key] = lock
            return lock

    def _obs_cached(self, key: str, producer, *, wait: bool = True):
        """TTL fan-out merge（每键一把锁、持锁跨 producer、同键一次抓取扇出）。

        wait=False 是回放采样线程的读口：同键有人正在抓就复用上一批（可能过期），
        绝不排队——采样节拍是硬 30Hz，排队等于把整轮拍子抵押出去。"""
        if self._obs_cache_ttl_s <= 0:
            return producer()
        lock = self._obs_lock(key)
        if lock.acquire(blocking=wait):
            try:
                cached = self._obs_cache.get(key)
                if (cached is not None
                        and time.monotonic() - cached[0] <= self._obs_cache_ttl_s):
                    return cached[1]
                value = producer()
                self._obs_cache[key] = (time.monotonic(), value)
                return value
            finally:
                lock.release()
        cached = self._obs_cache.get(key)
        if cached is not None:
            return cached[1]
        with lock:
            cached = self._obs_cache.get(key)
            if cached is not None:
                return cached[1]
            value = producer()
            self._obs_cache[key] = (time.monotonic(), value)
            return value

    def get_obs(self, rgb_only: bool = False):
        # Cache keys ARE distinct: rgb consumers never pay/vend the depth read,
        # depth consumers never get served a depth-less rgb batch from cache.
        if rgb_only:
            return self._obs_cached(
                "obs_rgb", lambda: self.backend.get_obs(include_depth=False),
            )
        return self._obs_cached(
            "obs_full", lambda: self.backend.get_obs(include_depth=True),
        )

    def get_rgb_obs(self):
        # "rgb" 只被回放采样线程消费（ReplayObsAdapter）——**不走 TTL 批帧**：
        # 这个键没有第二个消费者（VLA 走 obs_rgb、watcher/UI 走 obs_rgb/obs_full），
        # TTL 命中不省任何取帧，只把采样新鲜帧率按 1/TTL 封顶（代码默认 100ms
        # ⇒ 录制 ≤10Hz）。hub 自身的快照 memo 已经保证同一代帧只选一次。
        # 注：ActionController 本体同名方法覆盖本实现（MRO），两处必须一致。
        return self.backend.get_rgb_obs()

    def replay_status(self) -> dict:
        return self.replay.status()

    def replay_start(
        self,
        *,
        window_s: float,
        sample_hz: float,
        clear_buffer: bool,
        owner: str = "",
    ) -> dict:
        try:
            result = self.replay.start(
                window_s=window_s,
                sample_hz=sample_hz,
                clear_buffer=clear_buffer,
                owner=owner,
            )
            if result.get("denied"):
                # 会话归别人：本次 start 分毫未动，轨迹更不许 reset（reset 会
                # 清掉当前 run 的指令真值）。
                return result
            # CameraHub counters are process-lifetime totals. Save a baseline
            # for the owned replay window so the package health report uses
            # per-run source counts.
            if clear_buffer or getattr(self, "_camera_totals_baseline", None) is None:
                self._camera_totals_baseline = self._camera_totals()
            if clear_buffer:
                # StartReplay(clear_buffer) is issued once per task by the
                # platform. Seed the command timeline with the task-start
                # measured pose; camera/sample replay remains independent.
                state = self.backend.get_state()
                left_gripper = self._gripper(state.left.gripper)
                right_gripper = self._gripper(state.right.gripper)
                trajectory = self.trajectory.reset(
                    left_pose=state.left.end_pose,
                    right_pose=state.right.end_pose,
                    left_gripper=left_gripper,
                    right_gripper=right_gripper,
                    source_chunk="task_start",
                    control_dt_s=0.0,
                )
                result.update(trajectory)
            else:
                result.update(self.trajectory.status())
            return result
        except ValueError as exc:
            raise InvalidArgument(str(exc)) from exc

    def replay_stop(self, *, clear_buffer: bool, owner: str = "") -> dict:
        result = self.replay.stop(clear_buffer=clear_buffer, owner=owner)
        if result.get("denied"):
            # 会话归别人：采样未停，轨迹 dump 同样不许写——stale 任务的 dump
            # 会把当前 run 的真值文件覆盖成前任数据。
            return result
        # F3.5 (replay-alignment-audit.md): freeze the ground-truth trajectory
        # (every command actually sent, with wall clocks) next to the samples,
        # where the platform picks it up for the recording package. Idempotent
        # StopReplay calls re-dump and overwrite with the fuller set; a dump
        # failure never fails the stop.
        try:
            result["trajectory_dump"] = self.trajectory.dump_jsonl(
                Path(self.replay.root) / "trajectory.jsonl")
        except Exception as exc:  # noqa: BLE001
            result["trajectory_dump"] = {"error": f"{type(exc).__name__}: {exc}"}
        # 2026-09 录制健康档：与 trajectory.jsonl 同一落点、同一收窗时机，由
        # 平台在冻结点拷进包（recordings.py 的 recording_status.json）。里面是
        # ReplayStore 已经算好却**没有 RPC 出口**的数字（effective_hz /
        # duplicate_skipped / write_dropped / cadence 分位）+ 相机线累计台账
        # + 生效配置——「这个 run 录了多少帧、丢在哪、三视角为什么对不齐」
        # 从此是包内可查的事实，而不是 motion stdout 里的瞬时值。
        try:
            camera_totals = self._camera_totals_delta(
                self._camera_totals(),
                getattr(self, "_camera_totals_baseline", None),
            )
            result["status_dump"] = self.replay.dump_status_json(
                Path(self.replay.root) / "replay_status.json",
                extra={
                    "camera_hub": camera_totals,
                    "effective_config": {
                        "obs_cache_ttl_ms": round(
                            float(getattr(self, "_obs_cache_ttl_s", 0.0)) * 1000.0,
                            3),
                        "replay_sample_hz": float(
                            result.get("sample_hz") or 0.0),
                        "replay_window_s": float(
                            result.get("window_s") or 0.0),
                    },
                })
        except Exception as exc:  # noqa: BLE001
            result["status_dump"] = {"error": f"{type(exc).__name__}: {exc}"}
        finally:
            self._camera_totals_baseline = None
        return result

    def _camera_totals(self) -> dict:
        """相机线累计台账（后端没有相机 hub 时如实报不可用 + 原因）。"""
        getter = getattr(self.backend, "camera_totals", None)
        if not callable(getter):
            return {"source": "none", "available": False,
                    "reason": "backend has no camera hub", "streams": {},
                    "config": {}}
        try:
            return dict(getter())
        except Exception as exc:  # noqa: BLE001 - 台账是增强，绝不上抛
            return {"source": "none", "available": False,
                    "reason": f"{type(exc).__name__}: {exc}", "streams": {},
                    "config": {}}

    def replay_trajectory_status(self) -> dict:
        return self.trajectory.status()

    def _replay_control_status_locked(self, session: dict | None = None) -> dict:
        session = self._replay_control if session is None else session
        if not session:
            return {
                "ok": True,
                "active": False,
                "cursor_index": 0.0,
                "cursor_total": 0,
                "cursor_fraction": 0.0,
                "axis": 0.0,
                "direction": "",
                "speed": 0.0,
                "at_earliest": False,
                "at_latest": False,
                "trajectory_point_count": 0,
                "trajectory_generation": self.trajectory.status().get(
                    "trajectory_generation", 0),
                "error": "",
            }
        points = session["points"]
        total = len(points)
        cursor = float(session.get("cursor_index", 0.0))
        axis = float(session.get("axis", 0.0))
        direction = (
            "forward" if axis > session["deadzone"] else
            "backward" if axis < -session["deadzone"] else "hold"
        )
        speed = float(session.get("speed_ratio", 0.0))
        return {
            "ok": not bool(session.get("error")),
            "active": not bool(session.get("finished")),
            "cursor_index": cursor,
            "cursor_total": total,
            "cursor_fraction": (
                cursor / max(1, total - 1) if total > 1 else 0.0
            ),
            "axis": axis,
            "direction": direction,
            "speed": speed,
            "at_earliest": cursor <= 1e-6,
            "at_latest": cursor >= max(0, total - 1) - 1e-6,
            "trajectory_point_count": total,
            "trajectory_generation": session.get("generation", 0),
            "error": str(session.get("error") or ""),
        }

    @staticmethod
    def _replay_command(points: Sequence[TrajectoryPoint], cursor: float) -> Command:
        if not points:
            raise InvalidArgument("replay trajectory is empty")
        cursor = max(0.0, min(float(len(points) - 1), float(cursor)))
        index = min(len(points) - 1, int(math.floor(cursor)))
        if index >= len(points) - 1:
            point = points[-1]
            return Command(point.left_pose, point.right_pose,
                           point.left_gripper, point.right_gripper)
        alpha = cursor - index
        low, high = points[index], points[index + 1]
        def _pose(low_pose: Sequence[float], high_pose: Sequence[float]) -> tuple[float, ...]:
            values = tuple((1.0 - alpha) * a + alpha * b
                           for a, b in zip(low_pose, high_pose))
            # The command format stores quaternions in slots 3:7.  Linear
            # interpolation is adequate for the tiny control-period steps,
            # but renormalizing avoids feeding a slowly shrinking quaternion
            # to a backend when a long trajectory is scrubbed with a large
            # cursor stride.
            if len(values) >= 7:
                norm = math.sqrt(sum(value * value for value in values[3:7]))
                if norm > 1e-9:
                    values = values[:3] + tuple(value / norm for value in values[3:7]) + values[7:]
            return values

        return Command(
            left_pose=_pose(low.left_pose, high.left_pose),
            right_pose=_pose(low.right_pose, high.right_pose),
            left_gripper=((1.0 - alpha) * low.left_gripper
                          + alpha * high.left_gripper),
            right_gripper=((1.0 - alpha) * low.right_gripper
                          + alpha * high.right_gripper),
        )

    def _replay_safety_check(self, velocity_bad: int) -> int:
        """Run the non-position safety checks for a replay tick.

        A scrub may intentionally hold a far-away endpoint for several
        seconds while the physical arm catches up.  The normal chunk guard's
        consecutive tracking-error limit would abort exactly that required
        endpoint hold, so replay keeps the velocity guard but treats tracking
        error as expected convergence state.
        """
        state = self.backend.get_state()
        velocities = state.left.joints_vel + state.right.joints_vel
        max_velocity = max((abs(value) for value in velocities), default=0.0)
        velocity_bad = velocity_bad + 1 if max_velocity > self.config.max_joint_velocity_rad_s else 0
        if velocity_bad >= self.config.velocity_bad_limit:
            raise MotionAborted(
                "joint velocity guard tripped during replay at "
                f"{max_velocity:.3f} rad/s"
            )
        return velocity_bad

    def _replay_control_cleanup(self, session: dict, reason: str,
                                error: str = "") -> None:
        with self._replay_control_lock:
            if session.get("cleaned"):
                return
            session["cleaned"] = True
            session["finished"] = True
            if error:
                session["error"] = error
            if self._replay_control is session:
                self._replay_control = None
        try:
            # 回放收尾（含操作员确认转遥操）不是「谁都不用了」：VLA 或遥操
            # 紧接着就要接管。keep_session 让会话走空闲宽限保持热态，
            # 下一次 begin_control 直接复用（0ms），而不是先释放再花
            # 200–400ms 把 SDK/END_POSE 模式重新切回来。
            self._end_motion(reason, keep_session=not error)
        finally:
            self._action_lock.release()
        status = self._replay_control_status_locked(session)
        # ``status`` already contains an ``error`` field.  Build the payload
        # explicitly so a failure reason cannot be passed twice to the logger
        # (which would raise a secondary TypeError from the worker thread).
        status["error"] = str(error or status.get("error") or "")
        self._logger.write(
            "replay_control_stopped",
            reason=reason,
            **status,
        )

    def _replay_control_loop(self, session: dict) -> None:
        points: tuple[TrajectoryPoint, ...] = session["points"]
        period = session["period_s"]
        next_tick = time.monotonic()
        last_tick = next_tick
        tracking_bad = 0
        velocity_bad = 0
        tick = 0
        try:
            while not session["stop"].is_set():
                now = time.monotonic()
                elapsed = max(0.001, min(0.1, now - last_tick))
                last_tick = now
                with self._replay_control_lock:
                    axis = float(session.get("axis", 0.0))
                    axis_at = session.get("axis_at")
                    if (axis_at is None or
                            now - float(axis_at) > session["axis_timeout_s"]):
                        axis = 0.0
                        session["axis"] = 0.0
                    if abs(axis) <= session["deadzone"]:
                        session["direction_started_at"] = None
                        # A neutral stick ends the current acceleration phase.
                        # Reset the sign as well so a later hold in the same
                        # direction starts a fresh ramp instead of being stuck
                        # at min_speed_ratio forever.
                        session["direction"] = 0
                        session["speed_ratio"] = 0.0
                    else:
                        sign = 1 if axis > 0 else -1
                        previous_sign = int(session.get("direction", 0))
                        if (sign != previous_sign or
                                session.get("direction_started_at") is None):
                            session["direction"] = sign
                            session["direction_started_at"] = now
                        started = session.get("direction_started_at") or now
                        held_s = max(0.0, now - float(started))
                        progress = min(1.0, held_s / session["accel_s"])
                        magnitude = min(1.0, max(0.0, abs(axis)))
                        speed = (session["min_speed_ratio"]
                                 + (session["max_speed_ratio"]
                                    - session["min_speed_ratio"])
                                 * (progress ** 1.7)) * magnitude
                        session["speed_ratio"] = speed
                        point_dt = (points[min(len(points) - 1,
                                              max(0, int(session["cursor_index"])))].control_dt_s
                                    or period)
                        delta = sign * speed * elapsed / max(0.001, point_dt)
                        session["cursor_index"] = max(
                            0.0, min(float(len(points) - 1),
                                     float(session["cursor_index"]) + delta)
                        )
                    cursor = float(session["cursor_index"])
                    stop_sequence = int(session["stop_sequence"])
                self._ensure_active(
                    "lease-free", stop_sequence, lambda: True,
                    "replay control",
                )
                command = self._replay_command(points, cursor)
                self.backend.send_arm_end_pose(
                    command.left_pose, command.right_pose
                )
                if tick == 0 or tick % max(
                    1, int(round(self.config.gripper_control_dt_s / period))
                ) == 0:
                    self.backend.send_grippers(
                        command.left_gripper, command.right_gripper
                    )
                if tick % max(1, self.config.state_check_interval) == 0:
                    # Position error is allowed to persist while an endpoint
                    # is being chased; the worker keeps sending that endpoint
                    # until fresh feedback catches up.  Velocity limits still
                    # protect the physical controller.
                    velocity_bad = self._replay_safety_check(velocity_bad)
                if tick % 10 == 0:
                    # A bounded-rate telemetry stream makes post-run replay
                    # analysis useful without writing one JSON object per
                    # 100 Hz command.
                    self._logger.write(
                        "replay_control_tick",
                        request_id=session.get("request_id", ""),
                        **self._replay_control_status_locked(session),
                    )
                tick += 1
                next_tick += period
                sleep_s = next_tick - time.monotonic()
                if sleep_s > 0:
                    session["stop"].wait(sleep_s)
                else:
                    next_tick = time.monotonic()
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            if not session["stop"].is_set():
                self._logger.write("replay_control_failed", error=error)
                self._replay_control_cleanup(session, "replay_control_failed", error)
        finally:
            if session["stop"].is_set() and not session.get("cleaned"):
                self._replay_control_cleanup(
                    session, session.get("stop_reason") or "replay_control_stop"
                )

    def replay_control_start(self, *, request_id: str,
                             start_index: int = -1,
                             max_speed_ratio: float | None = None) -> dict:
        request_id = self._request_id(request_id)
        with self._replay_control_lock:
            if self._replay_control is not None:
                raise ControllerBusy("replay control is already active")
            points = self.trajectory.snapshot()
            if not points:
                raise InvalidArgument("task replay trajectory is empty")
            if not self._action_lock.acquire(blocking=False):
                raise ControllerBusy("another motion operation is active")
            try:
                self._begin_motion("replay-control")
            except Exception:
                self._action_lock.release()
                raise
            period = min(
                self.config.control_dt_default_s,
                max(self.config.control_dt_min_s, min(
                    self.config.control_dt_max_s,
                points[-1].control_dt_s or self.config.control_dt_default_s,
                )),
            )
            # Proto3 scalar fields default to zero when omitted. Preserve the
            # service default for old clients, while allowing the platform to
            # provide the persisted per-run system setting.
            requested_speed_ratio = max_speed_ratio
            if requested_speed_ratio in (None, 0, 0.0):
                requested_speed_ratio = self.config.replay_control_max_speed_ratio
            try:
                requested_speed_ratio = float(requested_speed_ratio)
            except (TypeError, ValueError):
                raise InvalidArgument("max_speed_ratio must be a finite number")
            if (not math.isfinite(requested_speed_ratio)
                    or not 0.2 <= requested_speed_ratio <= 8.0):
                raise InvalidArgument(
                    "max_speed_ratio must be in [0.2, 8.0]")
            cursor = float(
                len(points) - 1 if int(start_index) < 0 else
                max(0, min(len(points) - 1, int(start_index)))
            )
            session = {
                "request_id": request_id,
                "points": points,
                "cursor_index": cursor,
                "axis": 0.0,
                "axis_at": None,
                "direction": 0,
                "direction_started_at": None,
                "speed_ratio": 0.0,
                "deadzone": 0.05,
                "min_speed_ratio": 0.20,
                "max_speed_ratio": requested_speed_ratio,
                "accel_s": 2.0,
                "axis_timeout_s": 0.30,
                "period_s": period,
                "stop_sequence": self._stop_sequence,
                "stop": threading.Event(),
                "generation": self.trajectory.status().get(
                    "trajectory_generation", 0),
                "error": "",
                "finished": False,
                "cleaned": False,
            }
            self._replay_control = session
            try:
                # Send the initial endpoint immediately; the worker then
                # refreshes it at the same cadence as normal chunk execution.
                initial_command = self._replay_command(points, cursor)
                self.backend.send_arm_end_pose(
                    initial_command.left_pose, initial_command.right_pose
                )
                self.backend.send_grippers(
                    initial_command.left_gripper, initial_command.right_gripper
                )
                thread = threading.Thread(
                    target=self._replay_control_loop,
                    args=(session,),
                    name="replay-control-worker",
                    daemon=True,
                )
                session["thread"] = thread
                thread.start()
            except Exception as exc:
                # Do not leak the action lock/backend control lease if the
                # first endpoint cannot be sent.
                self._replay_control = None
                session["finished"] = True
                session["error"] = f"{type(exc).__name__}: {exc}"
                self._end_motion("replay_control_start_failed")
                self._action_lock.release()
                raise
            result = self._replay_control_status_locked(session)
        self._logger.write(
            "replay_control_started",
            request_id=request_id,
            **result,
        )
        return result

    def replay_control_update(self, *, request_id: str, axis: float) -> dict:
        request_id = self._request_id(request_id)
        try:
            axis = float(axis)
        except (TypeError, ValueError) as exc:
            raise InvalidArgument("replay axis must be finite") from exc
        if not math.isfinite(axis):
            raise InvalidArgument("replay axis must be finite")
        axis = max(-1.0, min(1.0, axis))
        with self._replay_control_lock:
            session = self._replay_control
            if session is None or session.get("finished"):
                raise InvalidArgument("replay control is not active")
            session["axis"] = axis
            session["axis_at"] = time.monotonic()
            result = self._replay_control_status_locked(session)
        self._logger.write(
            "replay_control_axis",
            request_id=request_id,
            **result,
        )
        return result

    def replay_control_stop(self, *, request_id: str, reason: str = "") -> dict:
        request_id = self._request_id(request_id)
        with self._replay_control_lock:
            session = self._replay_control
            if session is None:
                return self._replay_control_status_locked(None)
            session["stop_reason"] = str(reason or "replay_control_stop")
            session["stop"].set()
            thread = session.get("thread")
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=max(1.0, self.config.control_dt_default_s * 20))
        with self._replay_control_lock:
            if not session.get("cleaned"):
                # A worker blocked in a vendor call may outlive the bounded
                # join; leave ownership intact rather than releasing the
                # action lock underneath it.
                return self._replay_control_status_locked(session)
            result = self._replay_control_status_locked(session)
        # Confirming replay is the branch point for formal teleop.  Keep the
        # selected (possibly fractional/interpolated) pose as the active
        # timeline endpoint and archive the untouched original suffix for
        # training/error analysis.  Cancellation/cleanup stops do not rewrite
        # the task timeline.
        if str(reason or "").strip() == "replay_confirmed":
            try:
                cursor = float(result.get("cursor_index", 0.0))
                anchor = self._replay_command(session["points"], cursor)
                result.update(self.trajectory.fork_at(
                    cursor,
                    anchor_left_pose=anchor.left_pose,
                    anchor_right_pose=anchor.right_pose,
                    anchor_left_gripper=anchor.left_gripper,
                    anchor_right_gripper=anchor.right_gripper,
                    anchor_control_dt_s=(
                        session["points"][min(
                            len(session["points"]) - 1,
                            max(0, int(math.floor(cursor))),
                        )].control_dt_s
                        if session["points"] else 0.0
                    ),
                    source_chunk="replay_anchor",
                    source_step=int(math.floor(cursor)),
                ))
            except Exception as exc:  # branch preservation must not strand teleop
                self._logger.write(
                    "trajectory_fork_failed",
                    request_id=request_id,
                    cursor_index=result.get("cursor_index", 0.0),
                    error=f"{type(exc).__name__}: {exc}",
                )
        self._logger.write(
            "replay_control_stop_requested",
            request_id=request_id,
            reason=reason,
            **result,
        )
        return result

    def replay_get_frame(
        self,
        *,
        timestamp_unix_ms: int,
        offset_ms: int,
    ) -> dict:
        try:
            return self.replay.get_frame(
                timestamp_unix_ms=timestamp_unix_ms,
                offset_ms=offset_ms,
            )
        except ValueError as exc:
            raise InvalidArgument(str(exc)) from exc

    def replay_preview(
        self,
        *,
        lease_token: str,
        request_id: str,
        timestamp_unix_ms: int,
        offset_ms: int,
        duration_s: float,
        is_active: Callable[[], bool] = lambda: True,
    ) -> dict:
        """Move both arms smoothly to one buffered replay frame.

        ReplayStore remains read-only; this method is the guarded execution
        bridge used while the platform is in takeover ``replay`` phase. It
        deliberately skips endpoint hold (the joystick may issue another
        scrub immediately) but retains workspace/gripper normalization and the
        normal controller action lock/control lifecycle.
        """
        request_id = self._request_id(request_id)
        try:
            frame = self.replay.get_frame(
                timestamp_unix_ms=timestamp_unix_ms,
                offset_ms=offset_ms,
                interpolate=True,
            )
        except ValueError as exc:
            raise InvalidArgument(str(exc)) from exc
        state = frame.get("state") or {}
        left = state.get("left") or {}
        right = state.get("right") or {}
        try:
            left_pose = tuple(float(value) for value in left["end_pose"])
            right_pose = tuple(float(value) for value in right["end_pose"])
            left_gripper = float(left["gripper"])
            right_gripper = float(right["gripper"])
        except (KeyError, TypeError, ValueError) as exc:
            raise InvalidArgument("replay frame has an invalid robot state") from exc
        if len(left_pose) != 7 or len(right_pose) != 7:
            raise InvalidArgument("replay frame poses must contain seven values")
        left_rpy = _quat_to_euler_xyz(left_pose[3:])
        right_rpy = _quat_to_euler_xyz(right_pose[3:])
        # Normalize exactly as a regular guarded action would, then convert to
        # the controller's quaternion Command representation.
        action = [
            *left_pose[:3], *left_rpy, left_gripper,
            *right_pose[:3], *right_rpy, right_gripper,
        ]
        normalized = self._normalize_actions([action], enforce_workspace=True)[0]
        target = self._action_to_command(normalized)
        duration_s = float(duration_s or 0.2)
        if not math.isfinite(duration_s) or not 0.05 <= duration_s <= 1.0:
            raise InvalidArgument("replay preview duration_s must be in [0.05, 1]")
        if not self._action_lock.acquire(blocking=False):
            raise ControllerBusy("another motion operation is active")
        started = time.perf_counter()
        try:
            self._begin_motion(lease_token)
            initial = self.backend.get_state()
            with self._state_lock:
                stop_sequence = self._stop_sequence
            dt = self.config.control_dt_default_s
            steps = max(2, int(math.ceil(duration_s / dt)))
            for index in range(steps):
                self._ensure_active(
                    lease_token, stop_sequence, is_active, "replay preview"
                )
                blend = _smootherstep((index + 1) / steps)
                command = self._lerp_command(
                    Command(
                        left_pose=tuple(initial.left.end_pose),
                        right_pose=tuple(initial.right.end_pose),
                        left_gripper=self._gripper(initial.left.gripper),
                        right_gripper=self._gripper(initial.right.gripper),
                    ),
                    target,
                    blend,
                )
                self.backend.send_end_pose(
                    command.left_pose,
                    command.right_pose,
                    command.left_gripper,
                    command.right_gripper,
                )
                if index + 1 < steps:
                    time.sleep(dt)
            result = self._operation_result(started, request_id=request_id)
        except Exception as exc:
            reason = f"{type(exc).__name__}: {exc}"
            self.request_stop(reason)
            self._hold_current_locked()
            result = self._operation_result(
                started, request_id=request_id, error=reason
            )
        finally:
            # Keep the control session alive between joystick nudges. The
            # replay-follow overlay owns the master-arm hold until confirmation
            # or cancellation; ending with motion_complete lets its guard keep
            # the last pose instead of dropping the master arm to idle.
            self._end_motion("motion_complete")
            self._action_lock.release()
        result.update({
            # The gRPC ReplaySample adapter uses the canonical timestamp key
            # from the buffered frame (the target_* alias is platform-facing
            # metadata only).
            "timestamp_unix_ms": int(frame["timestamp_unix_ms"]),
            "interpolated_timestamp_unix_ms": int(
                frame.get("interpolated_timestamp_unix_ms",
                          frame["timestamp_unix_ms"])
            ),
            "target_timestamp_unix_ms": int(frame["timestamp_unix_ms"]),
            "requested_timestamp_unix_ms": int(
                frame.get("requested_timestamp_unix_ms", 0)
            ),
            "requested_delta_ms": int(frame.get("requested_delta_ms", 0)),
            # PreviewReplay is exposed as a ReplaySample by the gRPC server.
            # Keep the selected buffered frame state in the result in addition
            # to the measured post-motion state; the protobuf adapter needs
            # the former to serialize camera/state metadata after the preview
            # command has completed.
            "state": frame["state"],
            # PreviewReplay is serialized through the same ReplaySample
            # adapter as GetReplayFrame, so carry the buffered camera payload
            # through as well.  Without this field the adapter raises
            # KeyError("images") after the arm has already moved, leaving the
            # platform in an apparent no-op takeover state.
            "images": frame["images"],
            "final_state": self.get_state(),
        })
        self._logger.write(
            "replay_preview",
            request_id=request_id,
            target_timestamp_unix_ms=result["target_timestamp_unix_ms"],
            requested_delta_ms=result["requested_delta_ms"],
            duration_s=duration_s,
            ok=result["ok"],
            error=result["error"],
        )
        return result

    def replay_follow(self, *, request_id: str, enabled: bool) -> dict:
        """Toggle the temporary master/slave mirror used by replay adjustment."""
        started = time.perf_counter()
        request_id = self._request_id(request_id)
        fn = getattr(self.backend, "set_replay_follow", None)
        if fn is None:
            raise ControlError("backend does not support replay master-follow")
        try:
            result = fn(bool(enabled)) or {}
        except Exception as exc:
            raise ControlError(f"replay master-follow failed: {exc}") from exc
        result = {
            "ok": bool(result.get("ok", True)),
            "enabled": bool(result.get("enabled", enabled)),
            "error": str(result.get("error") or ""),
        }
        result.update(self._operation_result(
            started, request_id=request_id, error=result["error"] or None))
        return result

    def replay_stream(
        self,
        *,
        start_timestamp_unix_ms: int,
        start_offset_ms: int,
        duration_ms: int,
        max_samples: int,
    ):
        try:
            yield from self.replay.stream(
                start_timestamp_unix_ms=start_timestamp_unix_ms,
                start_offset_ms=start_offset_ms,
                duration_ms=duration_ms,
                max_samples=max_samples,
            )
        except ValueError as exc:
            raise InvalidArgument(str(exc)) from exc
