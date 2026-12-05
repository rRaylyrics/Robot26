"""上游 robocontrol 兼容适配器（非部署路径，保留）。

与 vendor_sdk 的区别：它用上游 `robocontrol_rpc` 那套逐点 `SetEndPose` 后端与它自带的
ROS2 节点；录制挂在同一个节点上（`Ros2RecordBackend(backend.ros_node)`）。
"""

from __future__ import annotations

__all__ = ["create_backend", "create_record_backend"]


def create_backend(**overrides: object):
    from ..legacy import RobocontrolBackend  # noqa: PLC0415 - 延迟导入，避免循环

    _ = overrides
    return RobocontrolBackend()


def create_record_backend(backend=None, **_overrides: object):
    # `record_backend` 是 motion/ 下的**顶层模块**（不在 backend 包里），
    # 所以只能绝对导入——三个点会越过顶层包（真机冒烟测出来的）。
    import record_backend as record_backend_mod  # noqa: PLC0415

    node = getattr(backend, "ros_node", None)
    if node is None:
        raise RuntimeError(
            "robocontrol 适配器的录制需要它自己的 ROS2 节点（backend.ros_node）")
    return record_backend_mod.Ros2RecordBackend(node)
