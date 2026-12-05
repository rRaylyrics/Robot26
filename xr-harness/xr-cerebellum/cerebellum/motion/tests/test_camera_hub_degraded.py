"""相机 hub 起不来时的**降级**语义（2026-09-17 现场事故的回归守卫）。

现场：前置相机帧率被拖到 ~7 fps + DDS 图上堆着历史读者时，`Ros2CameraHub`
在 10 s 启动窗口里凑不齐"同步三视图"，构造抛
`TimeoutError: timed out waiting for a fresh synchronized camera snapshot`；
而这一抛发生在 `SessionMixin.start()` 里 ⇒ **整个 motion 进程退出** ⇒
`restart: unless-stopped` 把它变成崩溃重启循环，每次重启又给相机发布者多挂一个
读者（实测该话题读者堆到 181 个），越滚越糟——**一路观测相机把机械臂服务带走了**。

本文件钉住修好后的语义：

1. hub 构造失败 → `_build_camera_hub()` 返回 `None` + 一行说明日志（不抛）；
2. hub 构造失败的原因可查（`_camera_hub_unavailable_reason()`），不是静默；
3. `_camera_hub is None` 时相机读口照旧可走 SDK 兜底（服务活着，只是这一路降级）；
4. 构造成功时原样返回 hub，且失败原因清空。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

CEREBELLUM_ROOT = Path(__file__).resolve().parents[2]
for path in (str(CEREBELLUM_ROOT), str(CEREBELLUM_ROOT / "motion")):
    if path not in sys.path:
        sys.path.insert(0, path)

from backend import io_loop_mixin  # noqa: E402
from backend import session_mixin  # noqa: E402


class _Hub:
    """够用的假 hub（只断言身份，不碰 ROS2）。"""

    def snapshot(self, **_kwargs):  # pragma: no cover - 本文件不取帧
        return {}


class _Harness(session_mixin.SessionMixin, io_loop_mixin.IoLoopMixin):
    """不带 ROS2/SDK 的裸宿主：只放降级路径需要的那几个属性。"""

    def __init__(self):
        # 假话题名（hub 在本文件里被 mock，不真订阅）：**不写任何 `/...` 形态的
        # 字符串**，否则棘轮的"命中清单"会因测试而漂移（/t/front 这类占位名
        # 也可能撞上 upstream 声明；清单只登记真实接口）。
        self._ros_camera_topics = {"camera_front": "front-topic", "camera_left": "left-topic",
                                   "camera_right": "right-topic", "depth": "depth-topic"}
        self._ros_camera_history_size = 64
        self._ros_camera_max_age_s = 0.5
        self._ros_camera_sync_tolerance_ms = 80
        self._ros_depth_sync_tolerance_ms = 100
        self._ros_camera_startup_timeout_s = 10.0
        self._ros_camera_snapshot_timeout_s = 1.0
        self._camera_hub = None
        self._last_camera_hub_error = None
        self._ros_camera_fallback_sdk = True
        self._last_camera_fallback_warning = 0.0
        self._camera_lock = __import__("threading").Lock()
        self._closed = False
        self._camera_hub_recovery_lock = __import__("threading").Lock()
        self._camera_hub_recovery_thread = None
        self._camera_hub_recovery_next_at = 0.0
        self._camera_hub_recovery_interval_s = 5.0
        self.sdk_calls = 0


def test_hub_construction_failure_degrades_instead_of_raising(monkeypatch, capsys):
    def boom(*_args, **_kwargs):
        raise TimeoutError(
            "timed out waiting for a fresh synchronized camera snapshot: "
            "camera_front=missing")

    monkeypatch.setattr(session_mixin, "Ros2CameraHub", boom)
    host = _Harness()
    assert host._build_camera_hub() is None
    assert host._camera_hub is None
    out = capsys.readouterr().out
    assert "相机 hub 起不来" in out and "TimeoutError" in out
    assert "降级" in out


def test_failure_reason_is_queryable(monkeypatch):
    def boom(*_args, **_kwargs):
        raise RuntimeError("no rclpy")

    monkeypatch.setattr(session_mixin, "Ros2CameraHub", boom)
    host = _Harness()
    assert host._camera_hub_unavailable_reason() == ""
    host._build_camera_hub()
    reason = host._camera_hub_unavailable_reason()
    assert "RuntimeError" in reason and "no rclpy" in reason


def test_success_returns_the_hub_and_clears_the_reason(monkeypatch):
    hub = _Hub()
    monkeypatch.setattr(session_mixin, "Ros2CameraHub", lambda *_a, **_k: hub)
    host = _Harness()
    assert host._build_camera_hub() is hub
    host._camera_hub = hub
    assert host._camera_hub_unavailable_reason() == ""


def test_missing_hub_falls_back_to_the_sdk_camera_path(monkeypatch):
    """服务活着、这一路降级：`_camera_hub is None` ⇒ 走 SDK 兜底而不是抛。"""

    def boom(*_args, **_kwargs):
        raise TimeoutError("front missing")

    monkeypatch.setattr(session_mixin, "Ros2CameraHub", boom)
    host = _Harness()
    host._build_camera_hub()

    class _SdkHost(_Harness):
        def _get_camera_images_unlocked(self, *, include_depth: bool):  # noqa: D401
            self.sdk_calls += 1
            return {"front": f"sdk-depth={include_depth}", "left": "l", "right": "r"}

    sdk = _SdkHost()
    sdk._build_camera_hub()
    assert sdk._camera_images(include_depth=False) == {
        "camera_front": "sdk-depth=False", "camera_left": "l", "camera_right": "r"}
    assert sdk.sdk_calls == 1
