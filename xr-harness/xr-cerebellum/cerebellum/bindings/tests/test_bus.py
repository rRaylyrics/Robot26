"""bindings/bus.py 契约测试（M1 2026-09-17 第三片）。

总线是"唯一通道访问入口"，也是 D4 迁移安全阀（`off/shadow/on`）的实现处。本文件
把它的每条纪律都翻成可证伪的用例：

- **默认不改行为**：族缺省 `off`，没人开时读通道必须失败，而不是偷偷连；
- **不冒充数据**：`planned`/无绑定/缺进程内实现的通道，读它必须给出**具体原因**；
- **写失败不静默**：只读通道写入必须报错；
- **shadow 必须能证伪**：喂进已知偏差（差 1e-3 / 缺字段 / 长度不同 / NaN）必须报警，
  完全一致的样本必须判 match；NaN == NaN 算一致（厂商用 NaN 表示"该轴无数据"）；
- **没比过 ≠ 比过都一样**：`shadow_ok()` 在零比对时必须返回 False。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

CEREBELLUM_ROOT = Path(__file__).resolve().parents[2]
if str(CEREBELLUM_ROOT) not in sys.path:
    sys.path.insert(0, str(CEREBELLUM_ROOT))

from bindings import registry as registry_mod  # noqa: E402
from bindings.bus import (  # noqa: E402
    BUS_ENV_PREFIX,
    FAMILIES,
    ChannelBus,
    ChannelUnavailable,
    family_mode,
    family_of,
)
from bindings.transports import FakeTransport, TransportError  # noqa: E402

DESKTOP = "desktop"


def _profile(profile_id: str = DESKTOP) -> dict:
    return registry_mod.load_machine_profile(profile_id)


def _bus(*, environ=None, transports=None, internal=None,
         profile_id: str = DESKTOP) -> ChannelBus:
    return ChannelBus(
        _profile(profile_id),
        registry=registry_mod.load_registry(),
        environ=environ if environ is not None else {},
        transports=transports,
        internal=internal,
    )


# ── 族与开关 ────────────────────────────────────────────────────────────────

def test_family_of_groups_channels_by_prefix():
    assert family_of("arm.left.pose") == "state"
    assert family_of("gripper.right.cmd") == "state"
    assert family_of("master_arm.left.pose") == "state"
    assert family_of("master_gripper.right.trigger") == "state"
    assert family_of("camera.face.rgb") == "camera"
    assert family_of("input.joystick.left") == "input"
    assert family_of("teleop.session") == "task"
    assert family_of("record.bag") == "record"
    assert family_of("log.bundle") == "record"
    assert family_of("telemetry.host") == "telemetry"
    assert family_of("network.rate") == "telemetry"
    assert family_of("power.voltage") == "power"
    assert family_of("something.unknown") == "other"


def test_family_mode_defaults_to_off():
    assert family_mode("state", {}) == "off"
    assert "state" in FAMILIES


def test_family_mode_reads_env_and_is_case_insensitive():
    env = {f"{BUS_ENV_PREFIX}STATE": "ShAdOw"}
    assert family_mode("state", env) == "shadow"
    env = {f"{BUS_ENV_PREFIX}STATE": "on"}
    assert family_mode("state", env) == "on"


def test_family_mode_rejects_garbage_instead_of_defaulting():
    """写错的开关值不许静默当 off —— 现场会以为"开了"。"""
    with pytest.raises(registry_mod.ProfileError) as excinfo:
        family_mode("state", {f"{BUS_ENV_PREFIX}STATE": "yes"})
    assert "STATE" in str(excinfo.value)


def test_bus_reports_modes_for_all_families():
    bus = _bus(environ={f"{BUS_ENV_PREFIX}STATE": "shadow"})
    modes = bus.modes()
    assert modes["state"] == "shadow"
    assert modes["camera"] == "off"
    assert set(modes) == set(FAMILIES)
    # enabled_families() 的语义是"有谁被打开了"，不是"所有族"
    assert bus.enabled_families() == ["state"]
    assert bus.enabled_families("off") == sorted(set(FAMILIES) - {"state"})


# ── 读：族开关 / 未绑定 / planned ───────────────────────────────────────────

def test_read_fails_when_family_is_off():
    bus = _bus()
    with pytest.raises(ChannelUnavailable) as excinfo:
        bus.read("arm.left.pose")
    message = str(excinfo.value)
    assert "off" in message
    assert f"{BUS_ENV_PREFIX}STATE" in message


def test_read_unknown_channel_reports_spelling():
    bus = _bus(environ={f"{BUS_ENV_PREFIX}STATE": "on"})
    with pytest.raises(ChannelUnavailable) as excinfo:
        bus.read("arm.left.poses")
    assert "规范里没有通道" in str(excinfo.value)


def test_read_planned_channel_says_unbound_not_error():
    bus = _bus(environ={f"{BUS_ENV_PREFIX}POWER": "on"})
    with pytest.raises(ChannelUnavailable) as excinfo:
        bus.read("power.voltage")
    assert "没有绑定" in str(excinfo.value)


def test_read_internal_channel_without_impl_is_explicit():
    bus = _bus(environ={f"{BUS_ENV_PREFIX}STATE": "on"}, profile_id="mock")
    with pytest.raises(ChannelUnavailable) as excinfo:
        bus.read("arm.left.pose")
    assert "internal" in str(excinfo.value)


def test_read_uses_registered_internal_impl():
    bus = _bus(
        environ={f"{BUS_ENV_PREFIX}STATE": "on"},
        internal={"arm.left.pose": lambda: {"position": [1.0, 2.0, 3.0]}},
        profile_id="mock",
    )
    reading = bus.read("arm.left.pose")
    assert reading.value == {"position": [1.0, 2.0, 3.0]}
    assert reading.family == "state"
    assert reading.mode == "on"
    assert reading.fresh is True


def test_read_uses_injected_transport_and_reports_freshness():
    transport = FakeTransport(name="arm.left.pose", template={"x": 1.0})
    bus = _bus(environ={f"{BUS_ENV_PREFIX}STATE": "on"},
               transports={"arm.left.pose": transport})
    reading = bus.read("arm.left.pose")
    assert reading.value == {"x": 1.0}
    assert reading.age_s < 0.5
    assert transport.reads == 1


def test_stale_sample_is_marked_not_fresh_and_strict_rejects_it():
    import time

    transport = FakeTransport(name="arm.left.pose", template={"x": 1.0})
    transport.set_sample_time(time.monotonic() - 5.0)
    bus = _bus(environ={f"{BUS_ENV_PREFIX}STATE": "on"},
               transports={"arm.left.pose": transport})
    reading = bus.read("arm.left.pose")
    assert reading.fresh is False
    assert reading.age_s >= 4.0
    with pytest.raises(ChannelUnavailable) as excinfo:
        bus.read("arm.left.pose", strict=True)
    assert "不新鲜" in str(excinfo.value)


def test_transport_failure_is_wrapped_with_channel_name():
    transport = FakeTransport(name="arm.left.pose", template={"x": 1.0})
    transport.set_error(TransportError("DDS 断了"))
    bus = _bus(environ={f"{BUS_ENV_PREFIX}STATE": "on"},
               transports={"arm.left.pose": transport})
    with pytest.raises(ChannelUnavailable) as excinfo:
        bus.read("arm.left.pose")
    assert "arm.left.pose" in str(excinfo.value)
    assert "DDS 断了" in str(excinfo.value)
    assert bus.metrics()["read_errors"]["arm.left.pose"] == 1


# ── snapshot / unavailable ─────────────────────────────────────────────────

def test_snapshot_returns_only_readable_channels():
    bus = _bus(
        environ={f"{BUS_ENV_PREFIX}STATE": "on"},
        internal={
            "arm.left.pose": lambda: {"x": 1.0},
            "arm.right.pose": lambda: {"x": 2.0},
        },
        profile_id="mock",
    )
    snapshot = bus.snapshot()
    assert set(snapshot) == {"arm.left.pose", "arm.right.pose"}
    assert snapshot["arm.right.pose"].value == {"x": 2.0}


def test_unavailable_lists_reasons_without_connecting():
    bus = _bus()
    reasons = bus.unavailable()
    assert reasons["arm.left.pose"].startswith("family_off")
    assert reasons["power.voltage"].startswith("family_off")
    # 族开着但仍无绑定（planned 占位）⇒ 原因是 unbound，而不是"开关没开"
    bus_power = _bus(environ={f"{BUS_ENV_PREFIX}POWER": "on"})
    assert bus_power.unavailable()["power.voltage"].startswith("unbound")
    bus_on = _bus(environ={f"{BUS_ENV_PREFIX}STATE": "on"}, profile_id="mock")
    assert bus_on.unavailable()["arm.left.pose"] == "internal_impl_missing"


def test_channel_bindings_exposes_registry_bindings_only():
    bus = _bus()
    bindings = bus.channel_bindings("state")
    assert bindings["arm.left.pose"]["topic"] == "/left_arm/end_pose"
    assert "camera.face.rgb" not in bindings
    assert "power.voltage" not in bus.channel_bindings()  # planned 无绑定


# ── 写 ─────────────────────────────────────────────────────────────────────

def test_write_rejects_in_direction_channel_before_transport():
    """in 通道（状态反馈）根本不该被写：拦在传输之前，连话题都不会碰。

    （"只读传输"是第二道防线，见 transports 侧测试：订阅型传输的 write 必须报错。）
    """
    bus = _bus(environ={f"{BUS_ENV_PREFIX}STATE": "on"})
    with pytest.raises(ChannelUnavailable) as excinfo:
        bus.write("arm.left.pose", {"x": 1.0})
    message = str(excinfo.value)
    assert "方向" in message and "'in'" in message


def test_write_uses_injected_transport_for_out_channel():
    transport = FakeTransport(name="arm.left.pose_cmd")
    bus = _bus(environ={f"{BUS_ENV_PREFIX}STATE": "on"},
               transports={"arm.left.pose_cmd": transport})
    bus.write("arm.left.pose_cmd", {"pose": [0.1, 0.2]})
    assert transport.writes == [{"pose": [0.1, 0.2]}]


# ── 订阅 ───────────────────────────────────────────────────────────────────

def test_subscribe_forwards_pushes_and_unsubscribes():
    transport = FakeTransport(name="arm.left.pose", template={"x": 0.0})
    bus = _bus(environ={f"{BUS_ENV_PREFIX}STATE": "on"},
               transports={"arm.left.pose": transport})
    seen: list = []
    unsubscribe = bus.subscribe("arm.left.pose", seen.append)
    transport.push({"x": 7.0})
    assert seen == [{"x": 7.0}]
    unsubscribe()
    transport.push({"x": 8.0})
    assert seen == [{"x": 7.0}]


# ── shadow 双跑比对（D4 的核心）────────────────────────────────────────────

def _shadow_bus(value):
    transport = FakeTransport(name="arm.left.pose", template=value)
    bus = _bus(environ={f"{BUS_ENV_PREFIX}STATE": "shadow"},
               transports={"arm.left.pose": transport})
    return bus, transport


def test_compare_is_skipped_when_family_is_off():
    bus = _bus()
    result = bus.compare("arm.left.pose", {"x": 1.0})
    assert result["status"] == "skipped"


def test_compare_matches_identical_values():
    bus, _ = _shadow_bus({"position": [1.0, 2.0, 3.0], "orientation": [0.0, 0.0, 0.0, 1.0]})
    result = bus.compare("arm.left.pose",
                         {"position": [1.0, 2.0, 3.0],
                          "orientation": [0.0, 0.0, 0.0, 1.0]},
                         legacy_timestamp_ms=123, legacy_source="header")
    assert result["status"] == "match"
    metrics = bus.metrics()["comparisons"]["arm.left.pose"]
    assert metrics["compared"] == 1 and metrics["matched"] == 1
    assert metrics["mismatched"] == 0


def test_compare_detects_small_numeric_drift_beyond_tolerance():
    bus, _ = _shadow_bus({"position": [1.0, 2.0, 3.0]})
    result = bus.compare("arm.left.pose", {"position": [1.0, 2.0, 3.001]})
    assert result["status"] == "mismatch"
    metrics = bus.metrics()["comparisons"]["arm.left.pose"]
    assert metrics["mismatched"] == 1
    example = metrics["examples"][0]
    assert example["channel"] == "arm.left.pose"
    assert example["legacy"]["position"][2] == 3.001


def test_compare_tolerance_is_configurable():
    bus, _ = _shadow_bus({"position": [1.0, 2.0, 3.0]})
    assert bus.compare("arm.left.pose", {"position": [1.0, 2.0, 3.001]},
                       tolerance=0.01)["status"] == "match"


def test_compare_detects_missing_field():
    """缺字段是必须报警的偏差：通道层多给/少给一个字段都不能放过。"""
    bus, _ = _shadow_bus({"position": [1.0], "orientation": [0.0, 0.0, 0.0, 1.0]})
    assert bus.compare("arm.left.pose", {"position": [1.0]})["status"] == "mismatch"


def test_compare_detects_length_difference():
    bus, _ = _shadow_bus({"position": [1.0, 2.0, 3.0]})
    assert bus.compare("arm.left.pose", {"position": [1.0, 2.0]})["status"] == "mismatch"


def test_compare_treats_nan_as_equal_to_nan():
    """厂商用 NaN 表示"该轴无数据"——这是真实语义，不是缺失。"""
    bus, _ = _shadow_bus({"position": [float("nan"), 2.0]})
    assert bus.compare("arm.left.pose",
                       {"position": [float("nan"), 2.0]})["status"] == "match"
    assert bus.compare("arm.left.pose",
                       {"position": [1.0, 2.0]})["status"] == "mismatch"


def test_compare_records_error_without_raising():
    transport = FakeTransport(name="arm.left.pose")
    transport.set_error(TransportError("还没数据"))
    bus = _bus(environ={f"{BUS_ENV_PREFIX}STATE": "shadow"},
               transports={"arm.left.pose": transport})
    result = bus.compare("arm.left.pose", {"x": 1.0})
    assert result["status"] == "error"
    assert bus.metrics()["comparisons"]["arm.left.pose"]["errors"] == 1


def test_shadow_ok_requires_actual_comparisons():
    bus, _ = _shadow_bus({"x": 1.0})
    ok, problems = bus.shadow_ok()
    assert ok is False
    assert any("还没有任何通道进入 shadow 比对" in item for item in problems)


def test_shadow_ok_true_after_clean_comparisons():
    bus, _ = _shadow_bus({"x": 1.0})
    for _ in range(5):
        bus.compare("arm.left.pose", {"x": 1.0})
    ok, problems = bus.shadow_ok()
    assert ok is True, problems


def test_shadow_ok_false_when_any_mismatch_or_error():
    bus, _ = _shadow_bus({"x": 1.0})
    bus.compare("arm.left.pose", {"x": 1.0})
    bus.compare("arm.left.pose", {"x": 2.0})
    ok, problems = bus.shadow_ok()
    assert ok is False
    assert any("偏差" in item for item in problems)


def test_metrics_expose_modes_and_open_transports():
    bus, _ = _shadow_bus({"x": 1.0})
    bus.compare("arm.left.pose", {"x": 1.0})
    metrics = bus.metrics()
    assert metrics["machine"] == DESKTOP
    assert metrics["modes"]["state"] == "shadow"
    assert metrics["transports_open"] == ["arm.left.pose"]


# ── 生命周期 ────────────────────────────────────────────────────────────────

def test_close_refuses_further_reads_even_with_injected_transport():
    """注入的传输归调用方所有（可能被多个消费者共享），总线不越权关闭它；
    但总线自己关掉之后，读它必须报"已关闭"。"""
    transport = FakeTransport(name="arm.left.pose", template={"x": 1.0})
    bus = _bus(environ={f"{BUS_ENV_PREFIX}STATE": "on"},
               transports={"arm.left.pose": transport})
    bus.read("arm.left.pose")
    bus.close()
    assert transport.closed is False
    with pytest.raises(ChannelUnavailable) as excinfo:
        bus.read("arm.left.pose")
    assert "已关闭" in str(excinfo.value)


def test_close_is_idempotent():
    bus = _bus()
    bus.close()
    bus.close()


def test_context_manager_closes_bus_not_injected_transport():
    transport = FakeTransport(name="arm.left.pose", template={"x": 1.0})
    with _bus(environ={f"{BUS_ENV_PREFIX}STATE": "on"},
              transports={"arm.left.pose": transport}) as bus:
        bus.read("arm.left.pose")
    assert bus.metrics()["transports_open"] == []
    assert transport.closed is False


# ── open_bus ───────────────────────────────────────────────────────────────

def test_open_bus_unknown_machine_lists_available(monkeypatch):
    from bindings import open_bus

    monkeypatch.setenv("XR_HARNESS_MACHINE", "no-such-machine")
    with pytest.raises(registry_mod.ProfileError) as excinfo:
        open_bus()
    message = str(excinfo.value)
    assert "no-such-machine" in message
    assert "desktop" in message and "mock" in message


# ── 真机联调后的比对语义（2026-09-17）─────────────────────────────────────
# 这三条是从真机（desktop-example，两条独立订阅）实测反推出来的纪律：
#   * 头戳相同 ⇒ 还是可能"隔了一拍"（实测 ~350Hz，毫秒戳会撞）；
#   * 头戳不同 ⇒ 一定不是同一拍，不许比数值（否则 200Hz 上必然误报）；
#   * 读数要带传输层的头戳，否则比对只能靠值里的时刻（joints 就没有）。

def test_reading_exposes_transport_header_stamp():
    from bindings.transports import FakeTransport

    transport = FakeTransport(name="arm.left.pose", template={"x": 1.0})
    bus = _bus(environ={f"{BUS_ENV_PREFIX}STATE": "on"},
               transports={"arm.left.pose": transport})
    reading = bus.read("arm.left.pose")
    assert reading.timestamp_unix_ms == 0          # FakeTransport 不带头戳
    assert reading.as_dict()["timestamp_unix_ms"] == 0


def test_compare_reports_skew_when_stamps_differ():
    """两端时刻不同 ⇒ `skew`：既不算匹配也不算偏差（真机 200Hz+ 的常态）。"""
    transport = FakeTransport(name="arm.left.pose", template={"x": 1.0})
    transport.set_sample_stamp_ms(2000)
    bus = _bus(environ={f"{BUS_ENV_PREFIX}STATE": "shadow"},
               transports={"arm.left.pose": transport})
    result = bus.compare("arm.left.pose", {"x": 1.0},
                         legacy_timestamp_ms=1000)
    assert result["status"] == "skew"
    assert result["skew_ms"] == 1000
    stats = bus.metrics()["comparisons"]["arm.left.pose"]
    assert stats["skewed"] == 1
    assert stats["compared"] == 0 and stats["mismatched"] == 0


def test_skew_does_not_satisfy_shadow_ok():
    """只有 skew、没有同拍比对的通道**不算达标**（"没比过"≠"比过都一样"）。"""
    transport = FakeTransport(name="arm.left.pose", template={"x": 1.0})
    transport.set_sample_stamp_ms(2000)
    bus = _bus(environ={f"{BUS_ENV_PREFIX}STATE": "shadow"},
               transports={"arm.left.pose": transport})
    for stamp in range(1000, 1005):
        bus.compare("arm.left.pose", {"x": 1.0}, legacy_timestamp_ms=stamp)
    ok, problems = bus.shadow_ok()
    assert ok is False
    assert any("同拍比对不足" in item for item in problems)


def test_skew_window_is_zero_for_normal_rates():
    """常规速率（<1000Hz）窗口为 0：头戳必须完全相等才算同拍。"""
    bus = _bus(environ={f"{BUS_ENV_PREFIX}STATE": "shadow"})
    assert bus._skew_window_ms("arm.left.pose") == 0          # 200Hz
    assert bus._skew_window_ms("gripper.left.opening") == 0   # 400Hz


def test_skew_window_refuses_to_claim_same_sample_above_1khz():
    """>=1000Hz：毫秒戳分不开相邻两拍 ⇒ 永不判同拍（宁可全 skew，也不误报偏差）。"""
    profile = registry_mod.load_machine_profile("desktop")
    registry = registry_mod.load_registry()
    registry["channels"]["arm.left.pose"]["rate_hz"] = 2000
    bus = ChannelBus(profile, registry=registry, environ={f"{BUS_ENV_PREFIX}STATE": "shadow"})
    assert bus._skew_window_ms("arm.left.pose") == -1


def test_tolerance_by_kind_matches_measured_jitter():
    """实测表：真机一拍抖动决定容差；未登记 kind 退回严格默认。"""
    from bindings.bus import tolerance_for_kind

    assert tolerance_for_kind("joints") == 0.1      # 电流量化一步 0.0586
    assert tolerance_for_kind("wrench") == 0.5
    assert tolerance_for_kind("pose") == 5e-4
    assert tolerance_for_kind("gripper_opening") == 5e-3
    assert tolerance_for_kind("no_such_kind") == 1e-6


def test_joints_tolerance_absorbs_one_quantum_but_catches_a_real_error():
    """一拍量化差不该报偏差；差一个量级（真解码错）必须报。"""
    transport = FakeTransport(name="arm.left.joints", template={})
    bus = _bus(environ={f"{BUS_ENV_PREFIX}STATE": "shadow"},
               transports={"arm.left.joints": transport})
    bus._transports["arm.left.joints"].set_value(
        {"pos": [0.0], "vel": [0.0098], "cur": [0.0586]})
    assert bus.compare("arm.left.joints",
                       {"pos": [0.0], "vel": [0.0], "cur": [0.0]})["status"] == "match"
    assert bus.compare("arm.left.joints",
                       {"pos": [0.0], "vel": [0.0], "cur": [5.0]})["status"] == "mismatch"


def test_compare_waits_for_first_sample():
    """订阅刚建、第一帧还没到 ⇒ 默认给一个短等待（真机联调：0 超时必报读失败）。"""
    from bindings.transports import TransportError

    class _SlowTransport(FakeTransport):
        def __init__(self):
            super().__init__(name="arm.left.pose")
            self.calls = 0

        def read(self, timeout_s=0.0):
            self.calls += 1
            if self.calls == 1:
                assert timeout_s > 0, "compare 必须给首帧一个等待窗口"
                self.set_value({"x": 1.0})
            return super().read(timeout_s)

    transport = _SlowTransport()
    bus = _bus(environ={f"{BUS_ENV_PREFIX}STATE": "shadow"},
               transports={"arm.left.pose": transport})
    result = bus.compare("arm.left.pose", {"x": 1.0})
    assert result["status"] == "match"
