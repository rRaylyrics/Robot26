"""`RobotRpc._resolve_views` 的相机来源契约（M2 2026-09-17：**一个订阅点**）。

历史行为：没传 `views`/`observation_provider` 时，工具集自己建一个 ROS2 节点订三路
话题（`Ros2CameraProvider`）。那让系统里有**两份互相独立的相机订阅实现**——换机器
要对两遍配置，两份还可能指向不同话题。

现在默认走 **motion GetObs**：motion 的 `camera_hub` 是全系统唯一的 ROS2 相机订阅点，
其余消费者都是它的客户端。本文件钉解析顺序与错误语义：

1. 显式 `views` 优先；2. 显式 `observation_provider` 次之；
3. 都没有 ⇒ 用 motion 观测（`motion_observation`）；4. 再没有 ⇒ 明确报错（**不**静默
   换成第二份 ROS2 订阅）；5. motion 报错/缺路 ⇒ 报错带上原因。

纯契约测试：不连 motion、不需要 ROS2。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

CEREBELLUM_ROOT = Path(__file__).resolve().parents[2]
ROBOT_SRC = CEREBELLUM_ROOT / "robot" / "src"
for path in (str(CEREBELLUM_ROOT), str(ROBOT_SRC)):
    if path not in sys.path:
        sys.path.insert(0, path)

from cerebellum_robot.robot_rpc import RobotRpc, VLAInferenceError  # noqa: E402

JPEG = {"camera_front": b"f", "camera_left": b"l", "camera_right": b"r"}


def _resolve(views=None, provider=None, motion=None):
    return RobotRpc._resolve_views(views, provider, motion)


def test_explicit_views_win_over_everything():
    motion_calls = []
    result = _resolve(views={"only": b"x"},
                      provider=lambda: JPEG,
                      motion=lambda: motion_calls.append(1) or {"rgb": JPEG})
    assert result == {"only": b"x"}
    assert motion_calls == []


def test_observation_provider_is_used_when_no_views():
    assert _resolve(provider=lambda: JPEG) == JPEG


def test_observation_provider_object_with_capture():
    class _Provider:
        def capture(self):
            return JPEG

    assert _resolve(provider=_Provider()) == JPEG


def test_motion_observation_is_the_default_fallback():
    """默认路径 = motion GetObs（唯一订阅点的客户端），不是自建 ROS2 订阅。"""
    calls = []

    def motion():
        calls.append(1)
        return {"rgb": JPEG, "depth": b"d", "error": ""}

    result = _resolve(motion=motion)
    assert calls == [1]
    assert result == JPEG


def test_motion_error_is_reported_with_reason():
    def motion():
        return {"rgb": {}, "error": "vendor timeout"}

    with pytest.raises(VLAInferenceError) as excinfo:
        _resolve(motion=motion)
    assert "vendor timeout" in str(excinfo.value)


def test_motion_missing_rgb_is_reported():
    with pytest.raises(VLAInferenceError) as excinfo:
        _resolve(motion=lambda: {"rgb": {}, "error": ""})
    assert "三路 RGB" in str(excinfo.value)


def test_motion_exception_is_wrapped_with_type():
    def motion():
        raise RuntimeError("gRPC 断了")

    with pytest.raises(VLAInferenceError) as excinfo:
        _resolve(motion=motion)
    assert "RuntimeError" in str(excinfo.value)
    assert "gRPC 断了" in str(excinfo.value)


def test_no_source_at_all_is_an_explicit_error():
    """没有来源 ⇒ 明确报错，**不**静默去建第二份 ROS2 订阅。"""
    with pytest.raises(VLAInferenceError) as excinfo:
        _resolve()
    assert "没有相机来源" in str(excinfo.value)


def test_non_mapping_provider_is_rejected():
    with pytest.raises(VLAInferenceError) as excinfo:
        _resolve(provider=lambda: ["not", "a", "mapping"])
    assert "mapping" in str(excinfo.value)


def test_ros2_provider_import_is_not_needed_on_the_default_path():
    """默认路径不许依赖 ROS2 直连实现（那是显式退路）。"""
    import cerebellum_robot.robot_rpc as module

    source = Path(module.__file__).read_text(encoding="utf-8")
    # 模块内不得再自行实例化 Ros2CameraProvider（只在公开导出里保留名字）
    assert "Ros2CameraProvider()" not in source
