"""厂商 SDK 执行适配器（默认部署路径）。

## 这个模块负责什么

**只负责"怎么把这个适配器构造出来"**：厂商 SDK 地址、状态/相机来源与各项超时、
录制后端选择。这些配置此前散在 `motion/server.py` 顶部与 `build_runtime()` 的
if/elif 分支里——适配器注册表能解析出名字，却还要回 server 找构造代码（M3 第二片
之前的过渡形态）。

现在 `build_runtime()` 只做三件事：解析名字 → `adapters.build_backend()` →
`adapters.build_record_backend()`。**厂商事实（地址/模式/量程/超时）集中在本目录**。

## 与 L2 的关系

`motion/controller/*` 只依赖 `RobotBackend` Protocol，不认识本模块；本模块可以改、
可以换，controller 一行不动（`git diff --stat motion/controller/` 为空是验收项）。
"""

from __future__ import annotations

import os

from ..core import RobotBackend  # noqa: F401 - 只用于类型标注

__all__ = [
    "CONFIG",
    "create_backend",
    "create_record_backend",
]


def _flag(name: str, default: str = "false") -> bool:
    return os.environ.get(name, default).strip().lower() in {"1", "true", "yes", "on"}


# 厂商 SDK 适配器的运行期配置（环境变量统一 CEREBELLUM_* 前缀）。
CONFIG = {
    "sdk_addr": os.environ.get("CEREBELLUM_VENDOR_SDK_ADDR", "127.0.0.1:50051"),
    "record_backend": os.environ.get("CEREBELLUM_MOTION_RECORD_BACKEND", "native"),
    # Vendor bag_process_mode：0 = 厂商自管上传队列（bag check/inventory/upload 都能看到
    # tar），1 = 只落本地。
    "record_bag_process_mode": int(
        os.environ.get("CEREBELLUM_MOTION_RECORD_BAG_PROCESS_MODE", "1")),
    "state_source": os.environ.get("CEREBELLUM_MOTION_STATE_SOURCE", "ros2"),
    "state_max_age_s": float(
        os.environ.get("CEREBELLUM_MOTION_STATE_MAX_AGE_S", "0.5")),
    "state_startup_timeout_s": float(
        os.environ.get("CEREBELLUM_MOTION_STATE_STARTUP_TIMEOUT_S", "15")),
    "state_fallback_sdk": _flag("CEREBELLUM_MOTION_STATE_FALLBACK_SDK"),
    "camera_source": os.environ.get("CEREBELLUM_MOTION_CAMERA_SOURCE", "ros2"),
    "camera_history_size": int(
        os.environ.get("CEREBELLUM_MOTION_CAMERA_HISTORY_SIZE", "64")),
    "camera_max_age_s": float(
        os.environ.get("CEREBELLUM_MOTION_CAMERA_MAX_AGE_S", "0.5")),
    # 三视角同步容差（2026-09 现场归因收紧 80 → 20）：hub 选帧是「锚 = 最新 front，
# 左右腕 = 全历史里 |Δ头戳| 最小者」，容差就是**允许配对到多旧的腕部帧**。
# 80ms = 30Hz 下 2.4 帧——「三视角时间帧没对齐」在数据层的直接来源（实测配对
# 偏差 p50=12ms / max=43ms，见 watcher/judge_one_mixin.py 的注释）。收到 20ms
# ≈ 0.6 帧后，凑不齐同步三元组会更频繁 → snapshot 等待 → 超时回落 SDK 串行取图
# （~570ms）。所以这个值必须与录制健康档（manifest.recording_health 的
# camera_hub.waits）一起看：现场 waits 飙升就调回去（env 可覆盖）。
    "camera_sync_tolerance_ms": int(
        os.environ.get("CEREBELLUM_MOTION_CAMERA_SYNC_TOLERANCE_MS", "20")),
    "depth_sync_tolerance_ms": int(
        os.environ.get("CEREBELLUM_MOTION_DEPTH_SYNC_TOLERANCE_MS", "100")),
    "camera_startup_timeout_s": float(
        os.environ.get("CEREBELLUM_MOTION_CAMERA_STARTUP_TIMEOUT_S", "10")),
    "camera_snapshot_timeout_s": float(
        os.environ.get("CEREBELLUM_MOTION_CAMERA_SNAPSHOT_TIMEOUT_S", "1")),
    "camera_fallback_sdk": _flag("CEREBELLUM_MOTION_CAMERA_FALLBACK_SDK"),
    "mode_settle_s": float(os.environ.get("CEREBELLUM_MOTION_MODE_SETTLE_S", "0.1")),
}


def create_backend(**overrides: object):
    """构造厂商 SDK 后端（`RobotBackend` 实现）。"""
    from ..vendor import VendorSdkBackend  # noqa: PLC0415 - 延迟导入，避免循环

    config = {**CONFIG, **overrides}
    return VendorSdkBackend(
        str(config["sdk_addr"]),
        mode_settle_s=max(0.0, float(config["mode_settle_s"])),
        state_source=str(config["state_source"]),
        ros_state_max_age_s=float(config["state_max_age_s"]),
        ros_state_startup_timeout_s=float(config["state_startup_timeout_s"]),
        ros_state_fallback_sdk=bool(config["state_fallback_sdk"]),
        camera_source=str(config["camera_source"]),
        ros_camera_history_size=int(config["camera_history_size"]),
        ros_camera_max_age_s=float(config["camera_max_age_s"]),
        ros_camera_sync_tolerance_ms=int(config["camera_sync_tolerance_ms"]),
        ros_depth_sync_tolerance_ms=int(config["depth_sync_tolerance_ms"]),
        ros_camera_startup_timeout_s=float(config["camera_startup_timeout_s"]),
        ros_camera_snapshot_timeout_s=float(config["camera_snapshot_timeout_s"]),
        ros_camera_fallback_sdk=bool(config["camera_fallback_sdk"]),
    )


def create_record_backend(backend=None, **overrides: object):
    """构造录制后端（native / ros2 / mock 三选一，由环境变量决定）。

    - `native`（默认）：平台自有的 ReplayStore + recordings.py 编码——厂商 RecorderAct
      不是生产依赖；
    - `ros2`：厂商 RecorderAct 兼容后端（显式 opt-in，需要 `bindings/vendor_record.py`
      能在本机解析出服务族）；
    - `mock`：CI。
    """
    # `record_backend` 是 motion/ 下的**顶层模块**（不在 backend 包里），
    # 所以只能绝对导入——三个点会越过顶层包（真机冒烟测出来的）。
    import record_backend as record_backend_mod  # noqa: PLC0415

    config = {**CONFIG, **overrides}
    choice = str(config["record_backend"])
    if choice == "native":
        return record_backend_mod.NativeRecordBackend()
    if choice == "mock":
        return record_backend_mod.MockRecordBackend()
    if choice == "ros2":
        if backend is not None and getattr(backend, "ros_node", None) is not None:
            return record_backend_mod.Ros2RecordBackend(backend.ros_node)
        return record_backend_mod.OwnedRos2RecordBackend()
    raise ValueError("CEREBELLUM_MOTION_RECORD_BACKEND must be native, ros2 or mock")
