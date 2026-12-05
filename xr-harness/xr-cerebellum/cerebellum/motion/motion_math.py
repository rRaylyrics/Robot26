#!/usr/bin/env python3
"""机械臂运动的纯几何/插值工具：夹取、距离、四元数（归一/夹角/nlerp/欧拉/旋转矩阵）、
点变换与 smootherstep。

从 motion/controller.py（2026-09 拆分）平移，公式逐字未改。抽出来的理由：这些函数
零依赖（只用标准库 math 与 typing），却被控制器、回放与手眼标定三处各自需要一份——
放在这里可以被任何人 import 而不牵扯 backend/ROS2/grpc。"""

from __future__ import annotations

import math
from typing import Sequence


__all__ = [
    "_clip",
    "_distance",
    "_euler_xyz_to_quat",
    "_quat_angle",
    "_quat_nlerp",
    "_quat_normalize",
    "_quat_to_euler_xyz",
    "_quat_to_rotation_matrix",
    "_smootherstep",
    "_transform_point",
]

def _invalid_argument(message: str) -> Exception:
    """参数错误的惰性构造：延迟取 controller.InvalidArgument，避免两模块互相导入。"""
    from controller import InvalidArgument  # noqa: PLC0415  本模块被 controller import

    return InvalidArgument(message)


def _clip(value: float, low: float, high: float) -> float:
    return min(high, max(low, value))


def _distance(a: Sequence[float], b: Sequence[float]) -> float:
    return math.sqrt(sum((x - y) ** 2 for x, y in zip(a, b)))


def _quat_normalize(quat: Sequence[float]) -> tuple[float, float, float, float]:
    norm = math.sqrt(sum(value * value for value in quat))
    if norm < 1e-12:
        raise _invalid_argument("zero-length quaternion")
    return tuple(value / norm for value in quat)  # type: ignore[return-value]


def _euler_xyz_to_quat(
    roll: float, pitch: float, yaw: float
) -> tuple[float, float, float, float]:
    cr, sr = math.cos(roll / 2.0), math.sin(roll / 2.0)
    cp, sp = math.cos(pitch / 2.0), math.sin(pitch / 2.0)
    cy, sy = math.cos(yaw / 2.0), math.sin(yaw / 2.0)
    return _quat_normalize(
        (
            sr * cp * cy - cr * sp * sy,
            cr * sp * cy + sr * cp * sy,
            cr * cp * sy - sr * sp * cy,
            cr * cp * cy + sr * sp * sy,
        )
    )


def _quat_angle(a: Sequence[float], b: Sequence[float]) -> float:
    qa, qb = _quat_normalize(a), _quat_normalize(b)
    dot = abs(sum(x * y for x, y in zip(qa, qb)))
    return 2.0 * math.acos(_clip(dot, -1.0, 1.0))


def _quat_nlerp(
    a: Sequence[float], b: Sequence[float], blend: float
) -> tuple[float, float, float, float]:
    qa, qb = _quat_normalize(a), _quat_normalize(b)
    if sum(x * y for x, y in zip(qa, qb)) < 0:
        qb = tuple(-value for value in qb)
    return _quat_normalize(
        tuple((1.0 - blend) * x + blend * y for x, y in zip(qa, qb))
    )


def _quat_to_euler_xyz(
    quat: Sequence[float],
) -> tuple[float, float, float]:
    x, y, z, w = _quat_normalize(quat)
    sin_roll_cos_pitch = 2.0 * (w * x + y * z)
    cos_roll_cos_pitch = 1.0 - 2.0 * (x * x + y * y)
    roll = math.atan2(sin_roll_cos_pitch, cos_roll_cos_pitch)
    sin_pitch = 2.0 * (w * y - z * x)
    pitch = math.copysign(math.pi / 2.0, sin_pitch) if abs(sin_pitch) >= 1.0 else math.asin(sin_pitch)
    sin_yaw_cos_pitch = 2.0 * (w * z + x * y)
    cos_yaw_cos_pitch = 1.0 - 2.0 * (y * y + z * z)
    yaw = math.atan2(sin_yaw_cos_pitch, cos_yaw_cos_pitch)
    return roll, pitch, yaw


def _quat_to_rotation_matrix(quat: Sequence[float]) -> tuple[tuple[float, ...], ...]:
    x, y, z, w = _quat_normalize(quat)
    return (
        (1.0 - 2.0 * (y * y + z * z), 2.0 * (x * y - z * w), 2.0 * (x * z + y * w)),
        (2.0 * (x * y + z * w), 1.0 - 2.0 * (x * x + z * z), 2.0 * (y * z - x * w)),
        (2.0 * (x * z - y * w), 2.0 * (y * z + x * w), 1.0 - 2.0 * (x * x + y * y)),
    )


def _transform_point(matrix: Sequence[float], point: Sequence[float]) -> tuple[float, float, float]:
    return tuple(
        sum(matrix[row * 4 + column] * point[column] for column in range(3))
        + matrix[row * 4 + 3]
        for row in range(3)
    )  # type: ignore[return-value]


def _smootherstep(value: float) -> float:
    return value**3 * (value * (value * 6.0 - 15.0) + 10.0)
