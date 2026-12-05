#!/usr/bin/env python3
"""厂商 SDK 后端主体（VendorSdkBackend）：按 MRO 组合上面的 mixin。

从 motion/backend.py（2026-09 拆分）平移：类名、方法名、方法体与类属性逐字不变，只是实现分到同级 mixin 模块。读实现按关注点直达（会话/遥操/位姿/跟随/租约/图像各一文件）；对外仍只认 from backend import VendorSdkBackend。"""

from .calibration_mixin import CalibrationMixin
from .control_mixin import ControlMixin
from .delivery_mixin import DeliveryMixin
from .follow_mixin import FollowMixin
from .io_loop_mixin import IoLoopMixin
from .pose_mixin import PoseMixin
from .sdk_task_mixin import SdkTaskMixin
from .session_mixin import SessionMixin
from .standby_mixin import StandbyMixin
from .teleop_mixin import TeleopMixin
from .teleop_rpc_mixin import TeleopRpcMixin

class VendorSdkBackend(SessionMixin, IoLoopMixin, StandbyMixin, TeleopMixin, TeleopRpcMixin, PoseMixin, DeliveryMixin, SdkTaskMixin, FollowMixin, ControlMixin, CalibrationMixin):
    """适配机器人内置 sdk_server gRPC 服务的后端（原 backend.py 483-3255 段）。"""

    """Adapter for the robot's built-in ``sdk_server`` gRPC service.

    Read-only calls work at all times. Each motion RPC calls ``begin_control``
    to start the vendor heartbeat, enter SDK work mode, and select dual-arm
    end-pose control. A short idle grace keeps that session alive between
    consecutive VLA chunks; explicit stops and shutdown still end it.
    """

    name = "vendor_sdk"
