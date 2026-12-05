"""bindings/vendor_input.py 契约测试（M2 2026-09-17：人工输入族进通道层）。

platform 的接管键/判定键/扳机默认话题原先写死在 `platform/domains/input_buttons.py`。
默认值只在那台机器上对，换机器时操作员唯一的介入通道会**静默失效**。本文件钉：

1. desktop 解析出的 4 条话题与迁移前写死的**逐条一致**（搬家没改行为）；
2. 源码级不变量：`input_buttons.py` 里不再有话题字面量；
3. 没绑定这些输入的机器（`mock`）得到**空表**——"这台机器没有手柄"是正常回答；
4. 通道层不可用时退回**内置默认表**并打印警告（platform 不能失去接管手段）；
5. 纪律门：kind/direction 与规范不符、in 通道用裸 service 都要报错。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

CEREBELLUM_ROOT = Path(__file__).resolve().parents[2]
if str(CEREBELLUM_ROOT) not in sys.path:
    sys.path.insert(0, str(CEREBELLUM_ROOT))

from bindings import registry as registry_mod  # noqa: E402
from bindings import vendor_input  # noqa: E402

# 迁移前 platform/domains/input_buttons.py 里的默认值（只读对照）。
MIGRATION_BASELINE = {
    "takeover_button": "/right_joystick/input",
    "execution_button": "/left_joystick/input",
    "master_gripper_left": "/master_left_gripper/joint_states",
    "master_gripper_right": "/master_right_gripper/joint_states",
}


def test_input_topics_match_migration_baseline():
    assert vendor_input.input_topics("desktop") == MIGRATION_BASELINE


def test_input_keys_are_stable():
    assert set(vendor_input.INPUT_KEYS) == set(MIGRATION_BASELINE)
    assert vendor_input.INPUT_KEYS["takeover_button"] == "input.joystick.right"
    assert vendor_input.INPUT_KEYS["execution_button"] == "input.joystick.left"


def test_mock_machine_has_no_input_topics():
    """mock 没有手柄/主臂 ⇒ 空表（如实回答"这台机器没有这个输入"）。"""
    assert vendor_input.input_topics("mock") == {}


def test_gateway_machine_binds_nothing_input_related():
    """HTTP 网关机没声明手柄/主臂 ⇒ 同样空表（不是报错）。"""
    assert vendor_input.input_topics("gateway-http") == {}


def test_fallback_table_is_used_and_warns_when_registry_missing(monkeypatch):
    """通道层不可用 ⇒ 退回内置默认表 + 一行警告（人工入口必须活下来）。"""
    warnings: list[str] = []
    monkeypatch.setattr(vendor_input, "registry_mod", None)
    result = vendor_input.input_topics(warn=warnings.append)
    assert result == MIGRATION_BASELINE
    assert warnings and "[channel-layer]" in warnings[0]


def test_empty_result_warns_but_returns_nothing(monkeypatch):
    """本机确实没有输入通道 ⇒ 空表 + 一句说明（不是退回默认，别假装有）。"""
    warnings: list[str] = []
    result = vendor_input.input_topics("mock", warn=warnings.append)
    assert result == {}
    assert warnings and "没有任何 ROS2 话题绑定" in warnings[0]


def test_source_carries_no_input_topic_literals():
    """源码级不变量：接管键模块里不再有厂商话题字面量。"""
    source = (CEREBELLUM_ROOT / "platform" / "domains"
              / "input_buttons.py").read_text(encoding="utf-8")
    for literal in MIGRATION_BASELINE.values():
        assert literal not in source, literal


def test_binding_layer_owns_the_fallback_literals():
    """兜底字面量只许住在通道层（厂商名唯一合法落点）。"""
    source = (CEREBELLUM_ROOT / "bindings" / "vendor_input.py"
              ).read_text(encoding="utf-8")
    for literal in MIGRATION_BASELINE.values():
        assert literal in source, literal


# ── 纪律门 ─────────────────────────────────────────────────────────────────

def test_kind_mismatch_is_rejected():
    profile = registry_mod.load_machine_profile("desktop")
    registry = registry_mod.load_registry()
    registry["channels"]["input.joystick.left"]["kind"] = "pose"
    table = registry_mod.resolve_channels(profile, registry)
    with pytest.raises(registry_mod.ProfileError) as excinfo:
        vendor_input.validate_input_bindings(profile, table)
    assert "kind" in str(excinfo.value)


def test_direction_mismatch_is_rejected():
    profile = registry_mod.load_machine_profile("desktop")
    registry = registry_mod.load_registry()
    registry["channels"]["input.joystick.left"]["direction"] = "out"
    table = registry_mod.resolve_channels(profile, registry)
    with pytest.raises(registry_mod.ProfileError) as excinfo:
        vendor_input.validate_input_bindings(profile, table)
    assert "direction" in str(excinfo.value)


def test_service_form_on_input_channel_is_rejected():
    profile = registry_mod.load_machine_profile("desktop")
    registry = registry_mod.load_registry()
    profile = dict(profile)
    bindings = dict(profile["bindings_channels"])
    bindings["input.joystick.left"] = {"owner": "vendor", "service": "/pad"}
    profile["bindings_channels"] = bindings
    table = registry_mod.resolve_channels(profile, registry)
    with pytest.raises(registry_mod.ProfileError) as excinfo:
        vendor_input.validate_input_bindings(profile, table)
    assert "不接受 service" in str(excinfo.value)


def test_internal_binding_is_allowed_and_yields_no_topic():
    """`owner: internal` 的输入（进程内产生）通过门禁但没有 ROS2 话题。"""
    profile = registry_mod.load_machine_profile("desktop")
    registry = registry_mod.load_registry()
    profile = dict(profile)
    bindings = dict(profile["bindings_channels"])
    bindings["input.joystick.left"] = {"owner": "internal", "adapter": "mock"}
    profile["bindings_channels"] = bindings
    table = registry_mod.resolve_channels(profile, registry)
    vendor_input.validate_input_bindings(profile, table)  # 不抛即通过
