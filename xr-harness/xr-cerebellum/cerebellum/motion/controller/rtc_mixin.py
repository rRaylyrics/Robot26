"""Continuous RTC publication with atomic, acknowledged queue replacement.

The clock counts successful dual-arm publications, not measured arrivals.
One session holds the normal motion ownership lock until final settle/stop.
"""

from collections import OrderedDict, deque
import threading
import time
from types import SimpleNamespace

from motion_math import _distance, _quat_angle, _quat_to_euler_xyz
from .core import ControllerBusy, InvalidArgument, MotionAborted


class RtcMixin:
    RTC_EMPTY_TIMEOUT_S = 1.0

    @staticmethod
    def _rtc_timing(session):
        gaps = sorted(gap for _, gap in session["publish_gaps"])
        return dict(
            last_publish_timestamp_unix_ms=session["last_publish_ms"],
            publish_gap_p50_ms=gaps[(len(gaps) - 1) // 2] if gaps else 0,
            publish_gap_p95_ms=gaps[min(len(gaps) - 1, int(len(gaps) * .95))] if gaps else 0,
            publish_gap_max_ms=max(gaps, default=0),
            publish_gap_session_max_ms=session["max_publish_gap_ms"],
            publish_gap_over_two_ticks=session["late_publish_count"],
            previous_handoff_gap_ms=session["handoff_gap_ms"],
        )

    def _rtc_snapshot(self, session):
        if session is None:
            return dict(ok=False, active=False, error="unknown RTC session")
        return dict(
            ok=not bool(session["error"]), session_id=session["id"],
            request_id=session["request_id"], active=session["active"],
            published_steps=session["published"],
            remaining_steps=max(0, len(session["commands"]) - session["cursor"]),
            accepted_start=session["accepted_start"], accepted_end=session["accepted_end"],
            load_published_steps=session["load"], control_dt_s=session["dt"],
            error=session["error"], queue_drained=session["drained"],
            observation_published_steps=0, observation_clock_valid=False,
        )

    def get_rtc_state(self, session_id, observation_timestamp_unix_ms=0):
        with self._rtc_lock:
            session = self._rtc_session
            if session is None or session["id"] != session_id:
                return dict(ok=False, session_id=session_id, active=False,
                            error="unknown RTC session")
            result = self._rtc_snapshot(session)
            stamp = int(observation_timestamp_unix_ms)
            history = session["history"]
            if (stamp > 0 and session["active"] and not session["finishing"]
                    and not session["drained"] and history
                    and history[0][0] <= stamp <= int(time.time() * 1000)):
                for timestamp, count in reversed(history):
                    if timestamp <= stamp:
                        result["observation_published_steps"] = count
                        result["observation_clock_valid"] = True
                        break
            return result

    def _rtc_reject(self, session, message):
        return {**self._rtc_snapshot(session), "ok": False, "error": message}

    def _rtc_closed(self, session_id):
        with self._rtc_close_lock:
            return session_id in self._rtc_closed_sessions

    def _rtc_mark_closed(self, session_id):
        with self._rtc_close_lock:
            self._rtc_closed_sessions.add(session_id)

    def _rtc_grid(self, actions, anchor, interpolation, mode, initial):
        if not anchor:
            anchor = [
                *initial.left.end_pose[:3], *_quat_to_euler_xyz(initial.left.end_pose[3:]),
                self._gripper(initial.left.gripper),
                *initial.right.end_pose[:3], *_quat_to_euler_xyz(initial.right.end_pose[3:]),
                self._gripper(initial.right.gripper),
            ]
        rows = self._normalize_actions([list(anchor), *[list(row) for row in actions]])
        command = self._action_to_command(rows[0])
        base = SimpleNamespace(
            left=SimpleNamespace(end_pose=command.left_pose, gripper=command.left_gripper),
            right=SimpleNamespace(end_pose=command.right_pose, gripper=command.right_gripper),
        )
        # Reuse the guarded interpolation, remove only its artificial
        # measured-state -> row-zero interval. Model row zero is exactly tick 0.
        if interpolation == 1:
            return self._commands(rows, base, 1, mode)
        return self._commands(rows, base, interpolation, mode)[interpolation:]

    def _rtc_validate_splice(self, previous, following):
        if previous is None or not self.config.software_motion_limits_enabled:
            return
        for old, new in ((previous.left_pose, following.left_pose),
                         (previous.right_pose, following.right_pose)):
            if (_distance(old[:3], new[:3]) > self.config.max_position_step_m
                    or _quat_angle(old[3:], new[3:]) > self.config.max_rotation_step_rad):
                raise InvalidArgument("RTC handoff exceeds configured pose step limits")

    def _rtc_start_worker(self, session):
        try:
            threading.Thread(target=self._rtc_publish_loop, args=(session,),
                             name="rtc-motion-publisher", daemon=True).start()
        except Exception as exc:
            # A failed thread launch must not leave an accepted owner with no
            # publisher capable of observing Stop or releasing the motion lock.
            session.update(active=False, finishing=True,
                           error=f"RTC publisher could not start: {exc}")
            self._rtc_mark_closed(session["id"])
            self._end_motion("rtc_start_failed", keep_session=False)
            self._action_lock.release()
            session["done"].set()
            raise

    def _rtc_confirm_hold(self, session, target):
        """Confirm the final dual-arm hold without advancing the model clock."""
        try:
            if target is None:
                raise RuntimeError("measured hold target is unavailable")
            timestamp = self.backend.publish_arm_end_pose_sync(*target)
        except Exception as exc:
            with self._rtc_lock:
                error = f"RTC final hold publication failed: {type(exc).__name__}: {exc}"
                session["error"] = f"{session['error']}; {error}" if session["error"] else error
            return False
        try:
            self._logger.write("rtc_final_hold_published", session_id=session["id"],
                               request_id=session["request_id"], timestamp_unix_ms=timestamp)
        except Exception:
            # Logging failure cannot undo an acknowledged physical hold.
            pass
        return True

    def _rtc_hold_current(self, session):
        return self._rtc_confirm_hold(session, self._hold_current_locked())

    def submit_rtc_chunk(self, *, session_id, request_id, instruction, actions,
                         control_dt_s, interpolation, interpolation_mode,
                         first_chunk=False, source_request_id="",
                         origin_published_steps=0, prefix_steps=0, anchor=()):
        session_id = self._request_id(session_id)
        request_id = self._request_id(request_id)
        dt = self._control_dt(control_dt_s)
        multiplier = self._interpolation(interpolation)
        mode = (interpolation_mode or "linear").strip().lower()
        if mode not in {"linear", "smootherstep", "pchip"}:
            raise InvalidArgument("invalid RTC interpolation mode")
        if not actions:
            raise InvalidArgument("RTC chunk requires future action rows")
        if not callable(getattr(self.backend, "publish_arm_end_pose_sync", None)):
            raise InvalidArgument("backend lacks acknowledged RTC pose publication")
        initial = None if anchor else self.backend.get_state()
        grid = self._rtc_grid(actions, anchor, multiplier, mode, initial)
        origin, prefix = int(origin_published_steps), int(prefix_steps)
        if origin < 0 or prefix < 0 or prefix >= len(grid):
            raise InvalidArgument("invalid RTC origin or prefix window")
        with self._rtc_lock:
            session = self._rtc_session
            if self._rtc_closed(session_id):
                return dict(ok=False, session_id=session_id, active=False,
                            error="RTC session is closed")
            if session and session["id"] == session_id and request_id in session["acks"]:
                return {**session["acks"][request_id],
                        "active": session["active"], "error": session["error"],
                        "ok": not bool(session["error"])}
            if first_chunk:
                if session and session["active"]:
                    return self._rtc_reject(session, "another RTC session is active")
                if origin or prefix or source_request_id:
                    raise InvalidArgument("first RTC chunk must have zero origin and no prefix")
                if not self._action_lock.acquire(blocking=False):
                    raise ControllerBusy("another motion operation is active")
                try:
                    # Capture before activation. A stop during activation must
                    # invalidate this request, not become its new baseline.
                    with self._state_lock:
                        stop_sequence = self._stop_sequence
                    self._begin_motion("")
                    # Activation can refresh stale state or switch modes. Use
                    # that fresh measurement for the physical cold handoff.
                    initial = self.backend.get_state()
                    initial_command = self._rtc_initial_command(initial)
                    first_model_target = grid[multiplier]
                    self._rtc_validate_splice(initial_command, first_model_target)
                    # Shape only the existing first model interval. No ticks
                    # are inserted: row one and every later model knot retain
                    # their original clock and target. Early RTC replacement
                    # copies these actual dense commands, not the raw row zero.
                    grid[0] = initial_command
                    for tick in range(1, multiplier):
                        grid[tick] = self._lerp_command(
                            initial_command, first_model_target, tick / multiplier)
                    session = dict(
                        id=session_id, request_id="", instruction=instruction, active=True,
                        error="", dt=dt, multiplier=multiplier, published=0,
                        commands=[], cursor=0, accepted_start=0, accepted_end=0, load=0,
                        last_command=initial_command, stop_sequence=stop_sequence,
                        finishing=False, requested_finish=False, drain=False, reason="", drained=False,
                        empty_since=None, done=threading.Event(), wake=threading.Event(),
                        acks=OrderedDict(), history=deque([(int(time.time()*1000), 0)]),
                        publish_gaps=deque(maxlen=512), last_publish_ms=0,
                        max_publish_gap_ms=0, late_publish_count=0, handoff_gap_ms=0,
                    )
                    self._rtc_session = session
                except Exception:
                    self._end_motion("rtc_start_failed")
                    self._action_lock.release()
                    raise
            elif session is None or session["id"] != session_id or not session["active"]:
                return dict(ok=False, session_id=session_id, active=False,
                            error="unknown or inactive RTC session")
            if session["finishing"]:
                return self._rtc_reject(session, "RTC session is finishing")
            if dt != session["dt"] or multiplier != session["multiplier"]:
                return self._rtc_reject(session, "RTC cadence changed within session")
            try:
                self._ensure_active("", session["stop_sequence"], lambda: True, "RTC stream")
            except Exception:
                if first_chunk:
                    session.update(finishing=True, drain=False, error="RTC start cancelled")
                    self._rtc_start_worker(session)
                raise
            if first_chunk and self._rtc_closed(session_id):
                session.update(finishing=True, drain=False, requested_finish=True,
                               reason="rtc_cancelled_during_activation")
                self._rtc_start_worker(session)
                return self._rtc_reject(session, "RTC session closed during activation")
            # Row zero describes the already-published anchor, not another
            # command to repeat. Count N therefore corresponds to grid tick N.
            elapsed = session["published"] - origin + 1
            if elapsed < 1 or elapsed >= len(grid):
                return self._rtc_reject(session, "RTC chunk origin is future or trajectory expired")
            if not first_chunk:
                if session["drained"]:
                    return self._rtc_reject(session, "RTC queue drained; finish and reanchor")
                if source_request_id != session["request_id"]:
                    return self._rtc_reject(session, "RTC source chunk is stale")
                if prefix <= 0 or elapsed > prefix + 1:
                    return self._rtc_reject(session, "RTC result arrived after protected prefix")
                protected_remaining = prefix - elapsed + 1
                old_remaining = len(session["commands"]) - session["cursor"]
                if old_remaining < protected_remaining:
                    return self._rtc_reject(session, "old RTC queue cannot cover protected prefix")
                # Preserve the exact already-accepted CONTROL-grid curve.
                # Interpolating only the old model knots can alter this curve.
                grid[elapsed:prefix + 1] = session["commands"][
                    session["cursor"]:session["cursor"] + protected_remaining]
            self._rtc_validate_splice(session["last_command"], grid[elapsed])
            if prefix + 1 < len(grid):
                self._rtc_validate_splice(grid[prefix], grid[prefix + 1])
            old_remaining = len(session["commands"]) - session["cursor"]
            timing = self._rtc_timing(session)
            session.update(commands=grid, cursor=elapsed, request_id=request_id,
                           accepted_start=elapsed, accepted_end=len(grid),
                           load=session["published"], drained=False, empty_since=None)
            result = self._rtc_snapshot(session)
            session["acks"][request_id] = result
            while len(session["acks"]) > self.config.idempotency_cache_size:
                session["acks"].popitem(last=False)
            if first_chunk:
                self._rtc_start_worker(session)
            session["wake"].set()
        self._logger.write("rtc_chunk_accepted", **result,
                           origin_published_steps=origin, prefix_steps=prefix,
                           old_queue_remaining=old_remaining,
                           prefix_preserved_ticks=max(0, prefix - elapsed + 1),
                           cold_start_ramp_ticks=multiplier if first_chunk else 0, **timing)
        return result

    def _rtc_initial_command(self, state):
        from .core import Command
        return Command(tuple(state.left.end_pose), tuple(state.right.end_pose),
                       self._gripper(state.left.gripper), self._gripper(state.right.gripper))

    def finish_rtc_stream(self, session_id, request_id="", drain=False, reason=""):
        session_id = self._request_id(session_id)
        # Registration never waits for SDK activation or a publication ACK.
        # Admission and the worker see this cancellation before sending a
        # future command even if Finish is still waiting for the RTC lock.
        with self._rtc_close_lock:
            self._rtc_closed_sessions.add(session_id)
            if not drain:
                self._rtc_cancelled_sessions.setdefault(session_id, reason or "rtc_cancelled")
        with self._rtc_lock:
            session = self._rtc_session
            if session is None or session["id"] != session_id:
                return dict(ok=False, session_id=session_id, active=False,
                            error="unknown RTC session; closed against late submissions")
            session["drain"] = bool(drain) and (
                not session["finishing"] or session["drain"])
            session["finishing"] = True
            session["requested_finish"] = True
            session["reason"] = reason or ("rtc_complete" if drain else "rtc_cancelled")
            session["wake"].set()
        session["done"].wait()
        with self._rtc_lock:
            return self._rtc_snapshot(session)

    def _rtc_publish_loop(self, session):
        # Row zero is an implicit anchor. Tick one belongs at +dt, not at t=0.
        deadline = time.monotonic() + session["dt"]
        tracking_bad = velocity_bad = 0
        failed = False
        expected_cancel = False
        hold_failed = False
        try:
            while True:
                delay = deadline - time.monotonic()
                if delay > 0:
                    session["wake"].wait(delay)
                    session["wake"].clear()
                    # Replacements wake ownership checks, never accelerate ticks.
                    if time.monotonic() < deadline:
                        with self._rtc_lock:
                            if not (session["finishing"] and not session["drain"]):
                                continue
                tick_started = time.monotonic()
                with self._rtc_lock:
                    self._ensure_active("", session["stop_sequence"], lambda: True, "RTC stream")
                    with self._rtc_close_lock:
                        cancel_reason = self._rtc_cancelled_sessions.get(session["id"])
                    if cancel_reason:
                        session.update(finishing=True, requested_finish=True,
                                       drain=False, reason=cancel_reason)
                    if session["finishing"] and not session["drain"]:
                        break
                    has_step = session["cursor"] < len(session["commands"])
                    if not has_step:
                        session["drained"] = True
                        if session["empty_since"] is None:
                            session["empty_since"] = time.monotonic()
                        if session["finishing"]:
                            break
                        if time.monotonic() - session["empty_since"] >= self.RTC_EMPTY_TIMEOUT_S:
                            session["reason"] = "rtc_queue_starved"
                            session["error"] = "RTC queue drained without a replacement"
                            session["finishing"] = True
                            failed = True
                            break
                    command = (session["commands"][session["cursor"]]
                               if has_step else session["last_command"])
                    index = session["cursor"]
                    request_id = session["request_id"]
                    timestamp = self.backend.publish_arm_end_pose_sync(
                        command.left_pose, command.right_pose)
                    if session["last_publish_ms"]:
                        gap = max(0, timestamp - session["last_publish_ms"])
                        session["publish_gaps"].append((timestamp, gap))
                        session["max_publish_gap_ms"] = max(session["max_publish_gap_ms"], gap)
                        session["late_publish_count"] += gap > session["dt"] * 2000
                        if has_step and index == session["accepted_start"]:
                            session["handoff_gap_ms"] = gap
                        while session["publish_gaps"] and session["publish_gaps"][0][0] < timestamp - 1000:
                            session["publish_gaps"].popleft()
                    session["last_publish_ms"] = timestamp
                    if has_step:
                        session["cursor"] += 1
                        session["published"] += 1
                        session["last_command"] = command
                        if session["cursor"] == len(session["commands"]):
                            session["drained"] = True
                        session["history"].append((timestamp, session["published"]))
                        while (len(session["history"]) > 1
                               and session["history"][1][0] < timestamp - 5000):
                            session["history"].popleft()
                        if index % session["multiplier"] == 0 or session["drained"]:
                            self.backend.send_grippers(command.left_gripper, command.right_gripper)
                if has_step:
                    try:
                        self.trajectory.append(
                            left_pose=command.left_pose, right_pose=command.right_pose,
                            left_gripper=command.left_gripper, right_gripper=command.right_gripper,
                            source_chunk=request_id, source_step=index,
                            control_dt_s=session["dt"], timestamp_unix_ms=timestamp)
                    except Exception as exc:
                        self._logger.write("rtc_trajectory_error", error=str(exc))
                    if (self.config.software_motion_limits_enabled
                            and session["published"] % self.config.state_check_interval == 0):
                        tracking_bad, velocity_bad = self._motion_guard(
                            command, tracking_bad, velocity_bad)
                # Keep phase when on time; never burst after a slow DDS call.
                deadline += session["dt"]
                now_after = time.monotonic()
                if deadline < now_after:
                    deadline = max(now_after, tick_started + session["dt"])
            if not failed and session["drain"]:
                if self.config.endpoint_hold_timeout_s > 0:
                    self._hold_endpoint_until_reached(
                        command=session["last_command"], control_dt_s=session["dt"],
                        lease_token="", stop_sequence=session["stop_sequence"],
                        is_active=lambda: session["drain"], request_id=session["request_id"])
                    target = session["last_command"]
                    hold_failed = not self._rtc_confirm_hold(
                        session, (target.left_pose, target.right_pose))
            else:
                hold_failed = not self._rtc_hold_current(session)
        except Exception as exc:
            failed = True
            expected_cancel = isinstance(exc, MotionAborted) and session["requested_finish"]
            with self._rtc_lock:
                session["error"] = f"{type(exc).__name__}: {exc}"
                session["finishing"] = True
            hold_failed = not self._rtc_hold_current(session)
        finally:
            reason = session["reason"] or ("rtc_failed" if failed else "rtc_complete")
            with self._state_lock:
                stop_abort = self._stop_sequence != session["stop_sequence"]
            # Preserve the existing hot handoff contract on completion and
            # operator stop; only a real publication/guard fault releases it.
            self._end_motion(reason, keep_session=(not hold_failed and (
                not failed or expected_cancel or stop_abort)))
            with self._rtc_lock:
                session["active"] = False
                session["finishing"] = True
                session["cursor"] = len(session["commands"])
                self._rtc_mark_closed(session["id"])
                result = self._rtc_snapshot(session)
                timing = self._rtc_timing(session)
            self._action_lock.release()
            try:
                self._logger.write("rtc_stream_finished", **result, reason=reason,
                                   outcome="fault" if hold_failed or (failed and not expected_cancel and not stop_abort)
                                   else "cancelled" if not session["drain"] else "complete", **timing)
            finally:
                session["done"].set()
