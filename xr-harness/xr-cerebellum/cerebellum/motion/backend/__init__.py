#!/usr/bin/env python3
"""机器人后端包：数据形状（core）+ 厂商 SDK 后端（vendor）+ 遗留 ROS2 / Mock。

从 motion/backend.py 单文件（3682 行）拆分而来（2026-09）。对外契约不变：

* from backend import MockBackend, VendorSdkBackend, RobocontrolBackend 照旧可用；
  core 的 dataclass / Protocol / 常量在包门原样再导出，离线回放与测试只依赖数据
  形状时不必碰 grpc；
* 数据形状与 SDK 适配器解耦：换厂商只动 vendor 与它的 mixin，回放/协议层不受影响；
* 单文件时代的 patch 语义保留：包门 __setattr__ 把属性写入转发给 core，模块对象
  （time/os/grpc）的补丁本就全局生效。

实现导航：core 数据与读口 · session 会话进程 · io_loop 状态刷新/图像/close ·
standby 备用直控 · teleop 接管桥 · teleop_rpc 遥操主 RPC · pose 位姿夹爪 ·
delivery 投递台账 · sdk_task SDK 任务与模式切换 · follow 主从跟随 · control 控制权
租约 · vendor 厂商后端主体 · legacy 遗留 ROS2 · mock 无机器人后端。"""

import sys
from types import ModuleType

from .core import (  # noqa: F401  数据形状与常量：包门再导出，调用点零改动
    DEFAULT_CAMERA_TOPICS,
    REALTIME_MODE_ENDPOSE_TELEOP,
    REALTIME_MODE_IDLE,
    REALTIME_MODE_POSE_INFERENCE_FOLLOW,
    REALTIME_MODE_SLAVE_END_POSE,
    REALTIME_MODE_STATUS_SUCCESS,
    ArmStateData,
    EncodedImageData,
    RobotBackend,
    RobotObservationData,
    RobotRgbObservationData,
    RobotStateData,
    Ros2StateReader,
    StateReader,
    _check_command_result,
    _float_list,
    _obs_timestamp_source,
    _scalar,
    _teleop_frame_worth_recording,
)
from .legacy import RobocontrolBackend  # noqa: F401
from .mock import MockBackend  # noqa: F401
from .vendor import VendorSdkBackend  # noqa: F401


def __getattr__(name):
    """Resolve names that live in backend.core."""
    from . import core
    try:
        return getattr(core, name)
    except AttributeError:
        raise AttributeError(
            'module %r has no attribute %r' % (__name__, name)) from None


class _BackendModule(ModuleType):
    """Package module whose collaborator writes land on core (monolith patch surface)."""

    def __setattr__(self, name, value):
        core = sys.modules.get(__name__ + '.core')
        if (core is not None and name != 'core'
                and not name.startswith('__') and hasattr(core, name)):
            setattr(core, name, value)
        super().__setattr__(name, value)


sys.modules[__name__].__class__ = _BackendModule
