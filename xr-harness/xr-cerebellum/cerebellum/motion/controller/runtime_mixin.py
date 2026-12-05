#!/usr/bin/env python3
"""运行时车道（RuntimeMixin）：租约、停止、状态与观测读口。

从 motion/controller.py（2026-09 拆分）平移：方法体逐行未改，只换了宿主 mixin。ActionController 在 action_mixin.py 里按 MRO 组合这些 mixin，运行期仍是同一个类。谁在驱动机器人、能不能驱动机器人由本组说了算：租约申请/续期/释放/查询、软停与急停、控制层状态快照以及给上层看的观测读口（含 TTL 批帧）。
"""

from .core import *  # noqa: F401,F403

import time

from backend import RobotBackend, RobotStateData

class RuntimeMixin:
    """租约/停止/状态/观测读口（原 controller.py 426-546 段）。"""

    def _record_teleop_point(
        self,
        *,
        left_pose: Sequence[float],
        right_pose: Sequence[float],
        left_gripper: float,
        right_gripper: float,
        source_chunk: str = "teleop",
        source_step: int = 0,
        control_dt_s: float = 0.0,
    ) -> None:
        """Append one successfully published master-arm teleop frame.

        Recording is diagnostic state and must never interrupt the physical
        teleop stream if the trajectory reaches its configured bound or a
        malformed vendor frame arrives.
        """
        try:
            self.trajectory.append(
                left_pose=left_pose,
                right_pose=right_pose,
                left_gripper=left_gripper,
                right_gripper=right_gripper,
                source_chunk=source_chunk,
                source_step=source_step,
                control_dt_s=control_dt_s,
            )
        except Exception as exc:  # noqa: BLE001
            self._logger.write(
                "teleop_trajectory_append_failed",
                source_chunk=source_chunk,
                source_step=source_step,
                error=f"{type(exc).__name__}: {exc}",
            )


    def acquire_lease(self, client_id: str, ttl_ms: int) -> dict:
        client_id = client_id.strip()
        if not client_id or len(client_id) > 128:
            raise InvalidArgument("client_id must contain 1..128 characters")
        ttl_ms = int(ttl_ms or self.config.lease_ttl_default_ms)
        return {
            "acquired": True,
            "lease_token": "lease-disabled",
            "client_id": client_id,
            "ttl_ms": ttl_ms,
            "expires_at_unix_ms": int(time.time() * 1000) + ttl_ms,
        }

    def renew_lease(self, token: str, ttl_ms: int) -> dict:
        del token
        ttl_ms = int(ttl_ms or self.config.lease_ttl_default_ms)
        return {
            "acquired": True,
            "lease_token": "lease-disabled",
            "client_id": "lease-free",
            "ttl_ms": ttl_ms,
            "expires_at_unix_ms": int(time.time() * 1000) + ttl_ms,
        }

    def release_lease(self, token: str, reason: str = "") -> dict:
        del token
        started = time.perf_counter()
        self._logger.write("lease_compatibility_release", reason=reason)
        return self._operation_result(started)

    def lease_snapshot(self) -> dict:
        return {"held": False, "client_id": "", "expires_in_ms": 0}

    def log_event(self, event: str, **payload) -> None:
        self._logger.write(event, **payload)

    def request_stop(self, reason: str) -> int:
        with self._state_lock:
            self._stop_sequence += 1
            self._last_stop_reason = reason
            sequence = self._stop_sequence
        self._logger.write("stop_requested", reason=reason, sequence=sequence)
        return sequence

    def get_state(self) -> StateSnapshot:
        robot_state = self.backend.get_state()
        with self._state_lock:
            return StateSnapshot(
                robot=robot_state,
                busy=self._busy,
                lease_client_id="",
                lease_expires_in_ms=0,
                last_stop_reason=self._last_stop_reason,
            )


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
        # "rgb" 只被回放采样线程消费（ReplayObsAdapter）——用不排队的读口，
        # 详见 action.ActionController.__init__ 的每键锁注记。
        return self._obs_cached("rgb", self.backend.get_rgb_obs, wait=False)
