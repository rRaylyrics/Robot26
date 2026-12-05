#!/usr/bin/env python3
"""回放后端视图（ReplayObsAdapter）：把控制器当成 ReplayStore 的 backend。

从 motion/controller.py（2026-09 拆分）平移：ReplayStore 只认 get_rgb_obs/get_state，这里把观测改走控制器 TTL 批帧（观察者扇出合并），状态保持直连 backend 原始读数（control 层的 StateSnapshot 外壳只有 busy/lease 元数据，回放持久化不需要它）。
"""

from .core import *  # noqa: F401,F403

from backend import RobotBackend, RobotStateData

class _ReplayObsAdapter:
    """ReplayStore 的 backend 视图：观测走控制器 TTL 批帧（观察者扇出合并），
    状态保持直连 backend 的原始 RobotState（control 层的 StateSnapshot 外壳
    只有 busy/lease/last_stop 元数据，replay 持久化的 ``_state_dict`` 只需要
    裸机器人状态——不能套壳）。"""

    def __init__(self, controller: "ActionController"):
        self._controller = controller

    def get_rgb_obs(self):
        return self._controller.get_rgb_obs()

    def get_state(self):
        return self._controller.backend.get_state()




# 公开别名：类名的下划线表示包内用途；外部（回放/测试/上层协议）用不带下划线
# 的名字引用更自然，两个名字指向同一个类。
ReplayObsAdapter = _ReplayObsAdapter
