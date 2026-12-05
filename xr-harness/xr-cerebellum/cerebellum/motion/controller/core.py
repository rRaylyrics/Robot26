#!/usr/bin/env python3
"""控制器共享内核：异常族、SafetyConfig 与校验、动作日志器、命令/状态数据类。

从 motion/controller.py（2026-09 拆分）平移，定义逐字未改。这些是所有 mixin 共用的地基：没有它们，任何一条车道都无法单独 import；放在这里也让外部（server/recording）可以只取数据类与配置而不牵扯 ROS2。
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
from collections import OrderedDict
from dataclasses import asdict, dataclass, fields
from datetime import datetime
from pathlib import Path
from typing import Callable, Sequence

from backend import RobotBackend, RobotStateData
from hand_eye_calibration import HandEyeCalibrationRun, HSV_MARKERS, Intrinsics
from motion_math import (  # noqa: F401  纯几何/插值工具（零依赖，回放与标定同样可用）
    _clip,
    _distance,
    _euler_xyz_to_quat,
    _quat_angle,
    _quat_nlerp,
    _quat_normalize,
    _quat_to_euler_xyz,
    _quat_to_rotation_matrix,
    _smootherstep,
    _transform_point,
)
from replay import CommandTrajectory, ReplayStore, TrajectoryPoint

class ControlError(RuntimeError):
    """Base error for errors safe to expose through the RPC boundary."""


class InvalidArgument(ControlError):
    pass


class LeaseError(ControlError):
    pass


class LeaseBusy(ControlError):
    pass


class ControllerBusy(ControlError):
    pass


class MotionAborted(ControlError):
    pass


@dataclass
class SafetyConfig:
    workspace_min: tuple[float, float, float] = (-0.08, -0.20, -0.18)
    workspace_max: tuple[float, float, float] = (0.35, 0.20, 0.15)
    software_motion_limits_enabled: bool = True
    gripper_min: float = -0.1
    gripper_max: float = 4.0
    gripper_reached_tolerance: float = 0.05
    gripper_control_dt_s: float = 0.005
    control_dt_default_s: float = 0.01
    control_dt_min_s: float = 0.005
    control_dt_max_s: float = 0.1
    interpolation_default: int = 7
    interpolation_max: int = 20
    interpolation_mode: str = "pchip"
    max_chunk_steps: int = 256
    max_position_step_m: float = 0.08
    max_rotation_step_rad: float = math.pi / 3.0
    tracking_error_m: float = 0.04
    tracking_bad_limit: int = 10
    max_joint_velocity_rad_s: float = 1.0
    velocity_bad_limit: int = 10
    state_check_interval: int = 5
    # 归零专用守护采样间隔（秒，而非步数——与 dt 解耦）：长时间连续插值的
    # 丝滑优先。同步 GetState 不再从每 50ms 的相邻节拍里扣除快门。
    home_state_check_interval_s: float = 0.25
    endpoint_hold_timeout_s: float = 3.0
    endpoint_hold_position_tolerance_m: float = 0.003
    endpoint_hold_rotation_tolerance_rad: float = 0.03
    endpoint_hold_stable_samples: int = 3
    hold_duration_s: float = 0.25
    lease_ttl_default_ms: int = 10_000
    lease_ttl_min_ms: int = 1_000
    lease_ttl_max_ms: int = 30_000
    lease_watchdog_interval_s: float = 0.05
    log_path: str = "/tmp/robocontrol_rpc.jsonl"
    log_every_n_steps: int = 1
    idempotency_cache_size: int = 256
    record_service_timeout_s: float = 10.0
    record_status_timeout_s: float = 5.0
    record_monitor_interval_s: float = 2.0
    record_start_idle_timeout_s: float = 300.0
    record_start_confirm_timeout_s: float = 10.0
    record_stop_idle_timeout_s: float = 900.0
    # Vendor RecorderAct bag_process_mode for new sessions: 0 = upload-managed
    # queue (vendor bag check/inventory/upload services all see the tar),
    # 1 = local-only tar the vendor management services cannot see.
    record_bag_process_mode: int = 1
    replay_autostart: bool = False
    replay_window_s: float = 30.0
    replay_sample_hz: float = 5.0
    replay_root: str = "/tmp/cerebellum_replay"
    replay_max_disk_mb: float = 4096.0
    # 匿名回放窗口的空闲自动收窗秒数（0 = 关闭）。run 持有者窗口不受影响；
    # 见 motion/replay.py ReplayStore 的待机采样策略。
    replay_idle_close_s: float = 300.0
    replay_max_trajectory_points: int = 1_500_000
    # Maximum replay cursor rate relative to the recorded control cadence.
    # A lower cap keeps a sustained stick hold smooth and predictable instead
    # of letting the cursor skip many recorded points in one control tick.
    # Default replay cursor cap.  Keep the initial hold deliberately gentle;
    # deployments may raise it per run up to the validated 8x limit.
    replay_control_max_speed_ratio: float = 3.0
    home_left_pose: tuple[float, ...] = (
        -0.0006899989,
        0.0004671164,
        0.0022464858,
        0.0069572798,
        -0.0006493725,
        0.0061076682,
        0.9999569346,
    )
    home_right_pose: tuple[float, ...] = (
        -0.0002220182,
        0.0001949882,
        -0.0000758999,
        0.0050893493,
        0.0052642942,
        0.0045452859,
        0.9999628624,
    )
    home_duration_s: float = 2.0
    home_gripper_open_position: float = 3.9
    # 抓夹归零目标不追求全开（全开可能碰到别的物体）：默认在结束时开度上
    # 「多开一点」即可（轻微松开）。显式 gripper_open_position 仍可覆盖。
    home_gripper_open_delta: float = 0.4
    # G 抓夹物理最大开度（真机实测 ~1.5）：delta 目标封顶于此，避免超程。
    home_gripper_open_max: float = 1.5
    # 归零到位后抓夹完全闭合（中性状态）。
    home_gripper_close_position: float = 0.0
    home_gripper_open_duration_s: float = 1.0
    # ── 抓夹零点校准（CalibrateGripperZero RPC，2026-09-19 右夹爪零点漂移
    # 事故后落地；用户定调：耗时长，不单挂进归位，平台留专门按钮）。厂商
    # auto-zero 双侧压硬止点重设编码器零点，完成后拉回 gripper 位置控制器
    # 并做闭合验证。以下两个旋钮只作用于这条维护链路。
    # 厂商 auto-zero 全程上限（s）：等待「双侧位置归稳」的最长时限，超时整个
    # 校准判失败（RPC 报错），机器人侧状态留给那次例程自己收尾。
    gripper_zero_recal_timeout_s: float = 45.0
    # 例程全程最短等待（s）：压止阶段位置被硬件停点钉死，纯位置判稳会把
    # 「还在写零点」误判成完成；实测例程 ~20s 跑完，判稳只在跨过本值后放行。
    gripper_zero_min_run_s: float = 20.0
    # 闭合验证判带（rad）：校准完成后命令两侧回到 home_gripper_close_position，
    # 位置落带（≈2-3mm 行程）内才记 ok；电机电流个体差异大，只记录不判据。
    gripper_zero_close_band_rad: float = 0.1
    camera_calibration_date: str = ""
    camera_calibration_robot_sn: str = ""
    head_camera_frame: str = "camera_head_front_color_optical_frame"
    left_neutral_from_head: tuple[float, ...] = ()
    right_neutral_from_head: tuple[float, ...] = ()
    left_tcp_offset: tuple[float, float, float] = (0.162, 0.0, 0.0)
    right_tcp_offset: tuple[float, float, float] = (0.162, 0.0, 0.0)


def load_config(path: str | None = None, **overrides) -> SafetyConfig:
    values = asdict(SafetyConfig())
    if path:
        loaded = json.loads(Path(path).read_text())
        unknown = sorted(set(loaded) - set(values))
        if unknown:
            raise ValueError(f"unknown config keys: {', '.join(unknown)}")
        values.update(loaded)
    values.update({key: value for key, value in overrides.items() if value is not None})
    tuple_fields = {
        "workspace_min",
        "workspace_max",
        "home_left_pose",
        "home_right_pose",
        "left_neutral_from_head",
        "right_neutral_from_head",
        "left_tcp_offset",
        "right_tcp_offset",
    }
    for key in tuple_fields:
        values[key] = tuple(float(item) for item in values[key])
    config = SafetyConfig(**values)
    _validate_config(config)
    return config


def _validate_config(config: SafetyConfig) -> None:
    if len(config.workspace_min) != 3 or len(config.workspace_max) != 3:
        raise ValueError("workspace bounds must have three values")
    if any(low >= high for low, high in zip(config.workspace_min, config.workspace_max)):
        raise ValueError("every workspace_min value must be below workspace_max")
    if len(config.home_left_pose) != 7 or len(config.home_right_pose) != 7:
        raise ValueError("home poses must have seven values")
    for name in ("left_tcp_offset", "right_tcp_offset"):
        if len(getattr(config, name)) != 3:
            raise ValueError(f"{name} must have three values")
    for name in ("left_neutral_from_head", "right_neutral_from_head"):
        matrix = getattr(config, name)
        if len(matrix) not in (0, 16):
            raise ValueError(f"{name} must be empty or a row-major 4x4 matrix")
        if matrix and any(
            abs(value - expected) > 1e-9
            for value, expected in zip(matrix[12:16], (0.0, 0.0, 0.0, 1.0))
        ):
            raise ValueError(f"{name} must have homogeneous bottom row [0,0,0,1]")
    if config.gripper_min >= config.gripper_max:
        raise ValueError("invalid gripper range")
    if config.gripper_reached_tolerance <= 0:
        raise ValueError("gripper_reached_tolerance must be positive")
    if config.gripper_control_dt_s <= 0:
        raise ValueError("gripper_control_dt_s must be positive")
    if config.gripper_zero_recal_timeout_s <= 0:
        raise ValueError("gripper_zero_recal_timeout_s must be positive")
    if not 0 <= config.gripper_zero_min_run_s < config.gripper_zero_recal_timeout_s:
        raise ValueError("gripper_zero_min_run_s must be in [0, gripper_zero_recal_timeout_s)")
    if config.gripper_zero_close_band_rad <= 0:
        raise ValueError("gripper_zero_close_band_rad must be positive")
    if not (
        0 < config.control_dt_min_s
        <= config.control_dt_default_s
        <= config.control_dt_max_s
    ):
        raise ValueError("invalid control_dt range/default")
    if not (
        0 < config.lease_ttl_min_ms
        <= config.lease_ttl_default_ms
        <= config.lease_ttl_max_ms
    ):
        raise ValueError("invalid lease TTL range/default")
    for name in (
        "interpolation_default",
        "interpolation_max",
        "max_chunk_steps",
        "tracking_bad_limit",
        "velocity_bad_limit",
        "state_check_interval",
        "endpoint_hold_stable_samples",
        "log_every_n_steps",
        "idempotency_cache_size",
    ):
        if getattr(config, name) <= 0:
            raise ValueError(f"{name} must be positive")
    if not 1.0 <= config.replay_window_s <= 3600.0:
        raise ValueError("replay_window_s must be in [1, 3600]")
    # 上限 120（2026-09-12）：节拍是取帧轮询，样本仍只在主相机出新帧时建
    # （motion/replay.py 的帧沿去重），过采样只买「不漏帧」，不涨数据量。
    if not 0.2 <= config.replay_sample_hz <= 120.0:
        raise ValueError("replay_sample_hz must be in [0.2, 120]")
    if not 64.0 <= config.replay_max_disk_mb <= 65536.0:
        raise ValueError("replay_max_disk_mb must be in [64, 65536]")
    if not config.replay_root.strip():
        raise ValueError("replay_root must not be empty")
    if config.interpolation_default > config.interpolation_max:
        raise ValueError("interpolation_default exceeds interpolation_max")
    if config.endpoint_hold_timeout_s < 0:
        raise ValueError("endpoint_hold_timeout_s must be non-negative")
    if config.home_state_check_interval_s <= 0:
        raise ValueError("home_state_check_interval_s must be positive")
    if config.endpoint_hold_position_tolerance_m <= 0:
        raise ValueError("endpoint_hold_position_tolerance_m must be positive")
    if config.endpoint_hold_rotation_tolerance_rad <= 0:
        raise ValueError("endpoint_hold_rotation_tolerance_rad must be positive")
    for field_info in fields(config):
        value = getattr(config, field_info.name)
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError(f"{field_info.name} must be finite")
    for name in (
        "record_service_timeout_s",
        "record_status_timeout_s",
        "record_monitor_interval_s",
        "record_start_idle_timeout_s",
        "record_start_confirm_timeout_s",
        "record_stop_idle_timeout_s",
    ):
        if getattr(config, name) <= 0:
            raise ValueError(f"{name} must be positive")
    if config.replay_max_trajectory_points <= 0:
        raise ValueError("replay_max_trajectory_points must be positive")
    if config.record_bag_process_mode not in (0, 1):
        raise ValueError("record_bag_process_mode must be 0 (upload queue) or 1 (local-only)")
    if not 0.2 <= config.replay_control_max_speed_ratio <= 8.0:
        raise ValueError("replay_control_max_speed_ratio must be in [0.2, 8.0]")


class JsonlActionLogger:
    def __init__(self, path: str):
        self._lock = threading.Lock()
        self._stream = None
        if path:
            log_path = Path(path)
            log_path.parent.mkdir(parents=True, exist_ok=True)
            self._stream = log_path.open("a", encoding="utf-8", buffering=1)

    def write(self, event: str, **payload) -> None:
        if self._stream is None:
            return
        now = datetime.now().astimezone()
        timestamp_unix_ms = int(now.timestamp() * 1000)
        record = {
            "timestamp": (
                f"{now:%Y-%m-%d %H:%M:%S}."
                f"{now.microsecond // 1000:03d}"
            ),
            "timestamp_unix_ms": timestamp_unix_ms,
            "event": event,
            **payload,
        }
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            self._stream.write(line + "\n")

    def close(self) -> None:
        with self._lock:
            if self._stream is not None:
                self._stream.close()
                self._stream = None


@dataclass(frozen=True)
class Command:
    left_pose: tuple[float, ...]
    right_pose: tuple[float, ...]
    left_gripper: float
    right_gripper: float


@dataclass
class StateSnapshot:
    robot: RobotStateData
    busy: bool
    lease_client_id: str
    lease_expires_in_ms: int
    last_stop_reason: str
