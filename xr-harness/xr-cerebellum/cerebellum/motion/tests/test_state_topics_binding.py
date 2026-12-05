"""motion/backend/core.py 的 Ros2StateReader 话题来源契约（M1 2026-09-17）。

**这个测试守的是一条历史事故级的边界**：状态读口曾经在 motion 里自带 8 条厂商
话题字面量。迁到通道层之后，话题一律由机器档案提供——一旦档案与读口键对不上，
`Ros2StateReader` 必须**拒绝构造**（订错话题/订不到话题比起不来危险得多），
而不是静默退化成"永远没有状态"。

纯契约测试：不 import rclpy、不连机器人（`Ros2StateReader.__init__` 的 ROS2 部分
在真正建订阅时才会用到，这里只走话题校验这一段）。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

CEREBELLUM_ROOT = Path(__file__).resolve().parents[2]
for path in (str(CEREBELLUM_ROOT), str(CEREBELLUM_ROOT / "motion")):
    if path not in sys.path:
        sys.path.insert(0, path)

from backend.core import Ros2StateReader  # noqa: E402
from bindings import vendor_state  # noqa: E402

_READER_KEYS = {
    ("left", "pose"), ("right", "pose"),
    ("left", "joints"), ("right", "joints"),
    ("left", "wrench"), ("right", "wrench"),
    ("left", "gripper"), ("right", "gripper"),
}


def _desktop_topics() -> dict:
    """只取从臂状态的 8 条（Ros2StateReader 需要的形状）。"""
    topics = vendor_state.state_topics()
    return {key: topics[key] for key in _READER_KEYS}


@pytest.fixture()
def fake_rclpy(monkeypatch):
    """把 `Ros2StateReader.__init__` 里的 rclpy 依赖假掉，并记下订阅了哪些话题。

    这个容器没装 ROS2。构造器里的话题校验（本文件真正要测的部分）在 `try:
    import rclpy` **之前**，但成功路径会走到 rclpy —— 用假的模块替换，就能在
    CI 里断言"注入的话题真的被拿去建订阅了"，同时不碰真实 DDS。
    """
    import types

    created: dict = {"subscriptions": []}

    class _Node:
        def create_subscription(self, msg_type, topic, callback, qos):
            created["subscriptions"].append(topic)
            return object()

        def destroy_node(self) -> None:
            return None

    class _Executor:
        def add_node(self, node) -> None:
            created["node"] = node

        def spin(self) -> None:  # pragma: no cover - 测试里不真的自旋
            return None

        def shutdown(self, timeout_sec: float = 0.0) -> None:
            return None

        def remove_node(self, node) -> None:
            return None

    def _enum(name: str):
        return type(name, (), {
            "KEEP_LAST": 1, "RELIABLE": 2, "VOLATILE": 3, "BEST_EFFORT": 4,
        })

    def _stub_module(name: str, attrs: dict):
        module = types.ModuleType(name)
        for attr, value in attrs.items():
            setattr(module, attr, value)
        monkeypatch.setitem(sys.modules, name, module)
        return module

    rclpy = _stub_module("rclpy", {
        "ok": lambda: True,
        "init": lambda **_kwargs: None,
        "shutdown": lambda: None,
        "create_node": lambda name: _Node(),
    })
    executors = _stub_module("rclpy.executors",
                             {"SingleThreadedExecutor": _Executor})
    qos = _stub_module("rclpy.qos", {
        "QoSProfile": lambda **_kwargs: None,
        "HistoryPolicy": _enum("HistoryPolicy"),
        "ReliabilityPolicy": _enum("ReliabilityPolicy"),
        "DurabilityPolicy": _enum("DurabilityPolicy"),
    })
    # `from rclpy.executors import ...` 需要父模块上挂好子模块
    rclpy.executors = executors
    rclpy.qos = qos
    _stub_module("geometry_msgs.msg", {
        "PoseStamped": type("PoseStamped", (), {}),
        "WrenchStamped": type("WrenchStamped", (), {}),
    })
    _stub_module("sensor_msgs.msg", {"JointState": type("JointState", (), {})})
    return created


def test_desktop_profile_covers_all_reader_keys():
    topics = _desktop_topics()
    assert set(topics) == _READER_KEYS
    assert all(str(topic).startswith("/") for topic in topics.values())
    # 8 条各不相同（同一个话题被两个读口键引用必然是配置错误）
    assert len(set(topics.values())) == 8


def test_reader_accepts_injected_topics_and_subscribes_them(fake_rclpy):
    """注入的话题必须**真的**被拿去建订阅（8 条，逐条对齐）。

    构造末尾的 `_wait_until_ready()` 在假 rclpy 下必然超时（没有 DDS），
    所以这里只断言"订了什么"——超时/关闭路径本身由 core 的既有测试覆盖。
    """
    topics = _desktop_topics()
    try:
        Ros2StateReader(backend_name="contract-test", topics=topics,
                        startup_timeout_s=0.05)
    except TimeoutError:
        pass
    assert sorted(fake_rclpy["subscriptions"]) == sorted(topics.values())
    assert len(fake_rclpy["subscriptions"]) == 8


def test_reader_rejects_empty_topics_map():
    """没给话题 = 明确失败（旧的"自带字面量"兜底已被移除）。"""
    with pytest.raises(ValueError) as excinfo:
        Ros2StateReader(backend_name="contract-test", topics={})
    assert "缺少状态话题" in str(excinfo.value)


def test_reader_rejects_partial_topics_map():
    partial = _desktop_topics()
    partial.pop(("left", "wrench"))
    with pytest.raises(ValueError) as excinfo:
        Ros2StateReader(backend_name="contract-test", topics=partial)
    assert "left/wrench" in str(excinfo.value)


def test_reader_rejects_master_mirror_topics():
    """§9.11 回归守卫：主臂/主夹爪镜像**不许**进读口。

    真机上厂商当前 build 不发布 `/master_*/...`；一旦把它们混进读口，
    `_wait_until_ready()` 会一直等到超时 ⇒ motion 起不来（2026-09-17 首次重建
    镜像就是这个）。这里用**全量** `state_topics()`（12 条）构造，必须当场报错，
    而不是等到 15 s 后超时。
    """
    full = vendor_state.state_topics()
    assert len(full) > len(_READER_KEYS), "档案里应当有主臂镜像通道，否则这条守卫无意义"
    with pytest.raises(ValueError) as excinfo:
        Ros2StateReader(backend_name="contract-test", topics=full)
    message = str(excinfo.value)
    assert "master_left/pose" in message and "控制环读口" in message


def test_production_caller_passes_only_the_control_readout():
    """**生产路径**（不是手搓子集）：session_mixin 从档案取的读口就是这 8 条。

    这正是 §9.11 漏掉的那一条——过去的测试用手写的 8 条子集去验读口，而生产代码
    传的是档案里的 12 条，于是测试全绿、真机起不来。
    """
    from backend import session_mixin  # noqa: PLC0415

    topics = session_mixin._state_topics_from_machine_profile()
    assert set(topics) == _READER_KEYS
    assert not any(str(key[0]).startswith("master") for key in topics)


def test_vendor_state_reader_topics_exclude_the_master_mirror():
    reader = vendor_state.reader_topics()
    assert set(reader) == _READER_KEYS
    assert set(vendor_state.CONTROL_STATE_CHANNELS) | set(
        vendor_state.MASTER_STATE_CHANNELS) == set(vendor_state.STATE_CHANNELS)
    for channel in vendor_state.MASTER_STATE_CHANNELS:
        assert channel not in {
            vendor_state.state_reader_keys()[key] for key in reader}


def test_reader_default_fallback_refuses_to_start():
    """未注入话题（调用方漏改）时，_TOPICS 的形状仍在，但值是空串 ⇒ 构造即拒。"""
    assert set(Ros2StateReader._TOPICS) == _READER_KEYS
    assert all(value == "" for value in Ros2StateReader._TOPICS.values())
    with pytest.raises(ValueError):
        Ros2StateReader(backend_name="contract-test")


def test_reader_keys_shape_matches_vendor_state_mapping():
    """vendor_state 的读口键必须覆盖 Ros2StateReader 需要的全部键。

    这条防的是"通道层加了新读口键、motion 侧却没人用/用错"的静默错配。
    """
    keys = {key for key, _channel in
            ((k, c) for k, c in vendor_state.state_reader_keys().items())
            if key[0] in ("left", "right")}
    assert keys == _READER_KEYS
