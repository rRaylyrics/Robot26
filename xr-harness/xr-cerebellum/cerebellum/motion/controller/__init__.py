#!/usr/bin/env python3
"""控制器包：安全状态机与运动执行（原 motion/controller.py 单文件 2838 行）。

2026-09 按关注点拆分，方法体逐行未改：

* core.py          异常族 / SafetyConfig 与校验 / 动作日志器 / 命令与状态数据类
* runtime_mixin.py 租约、停止、状态与观测读口（谁在驱动机器人）
* replay_mixin.py  轨迹回放会话、跟随与预览
* action_mixin.py  动作块执行、抓取、归位、遥操与手眼标定
* obs_adapter.py   回放后端视图（ReplayStore 只认的那两个读口）
* action.py        ActionController 本体（MRO 组合上述 mixin）

对外契约不变：from controller import ActionController, SafetyConfig, ... 照旧；
纯几何工具已另立 motion/motion_math.py（零依赖，回放与手眼标定同样可用）。"""

from .core import *  # noqa: F401,F403
from .core import (  # noqa: F401
    Command,
    ControlError,
    ControllerBusy,
    InvalidArgument,
    JsonlActionLogger,
    LeaseBusy,
    LeaseError,
    MotionAborted,
    SafetyConfig,
    StateSnapshot,
    load_config,
)
from .action import ActionController  # noqa: F401
from .obs_adapter import ReplayObsAdapter  # noqa: F401

__all__ = [
    "ActionController",
    "Command",
    "ControlError",
    "ControllerBusy",
    "InvalidArgument",
    "JsonlActionLogger",
    "LeaseBusy",
    "LeaseError",
    "MotionAborted",
    "ReplayObsAdapter",
    "SafetyConfig",
    "StateSnapshot",
    "load_config",
]
