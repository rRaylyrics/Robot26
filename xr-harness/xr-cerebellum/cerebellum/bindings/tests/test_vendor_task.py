"""bindings/vendor_task.py 契约测试（M3 第一片：厂商服务名不再写死在 motion 里）。

`/application/request/task_operation`、`get_current_task_info`、`/databridge/enable_control`
这三个**服务名**曾写死在 `motion/backend/{session,standby}_mixin.py` 里——服务名和话题名
一样属于"这台机器怎么接"的事实，写死意味着换机器要改 motion 代码。本文件钉：

1. desktop 解析出的三个服务名与迁移前**逐字一致**；
2. 源码级不变量：那两个 motion 文件里不再有厂商服务名字面量；
3. 兜底表只许住在通道层（`vendor_task._BUILTIN_FALLBACK`）；
4. 本机没有该服务时返回空表；通道层不可用时退回兜底表并打印警告；
5. 纪律门：kind/direction 与规范不符、绑定不是 service 形式都要报错。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

CEREBELLUM_ROOT = Path(__file__).resolve().parents[2]
if str(CEREBELLUM_ROOT) not in sys.path:
    sys.path.insert(0, str(CEREBELLUM_ROOT))

from bindings import registry as registry_mod  # noqa: E402
from bindings import vendor_task  # noqa: E402

# 迁移前 motion 侧写死的服务名（只读对照）。
MIGRATION_BASELINE = {
    "task_operation": "/application/request/task_operation",
    "current_task_info": "/application/request/get_current_task_info",
    "databridge_enable": "/databridge/enable_control",
    # 夹爪零点校准：出生即在档案（未经历 motion 写死阶段），入表口径同上
    "gripper_zero": "/gripper_auto_zero/start",
}

MOTION_FILES = ("backend/session_mixin.py", "backend/standby_mixin.py")


def test_task_services_match_migration_baseline():
    assert vendor_task.task_services("desktop") == MIGRATION_BASELINE


def test_service_keys_are_stable():
    assert set(vendor_task.TASK_SERVICES) == set(MIGRATION_BASELINE)
    assert vendor_task.TASK_SERVICES["task_operation"] == "task.vendor"
    assert vendor_task.TASK_SERVICES["databridge_enable"] == "teleop.databridge_control"


def test_fallback_table_matches_the_deployment_values():
    """兜底表就是迁移前的值——它保证档案坏了也不会把接管弄丢。"""
    assert vendor_task._BUILTIN_FALLBACK == MIGRATION_BASELINE


def test_motion_sources_carry_no_vendor_service_literals():
    """motion 里不许再有这三个服务名的**字面量**（内置兜底只许住通道层）。

    判据与扫描器一致——引号包起来的才算字面量；注释/文档字符串里写历史是可以的
    （"这里以前写死过什么"正是该留的信息）。
    """
    import re

    patterns = [(literal, re.compile(r"['\"]%s['\"]" % re.escape(literal)))
                for literal in MIGRATION_BASELINE.values()]
    for relative in MOTION_FILES:
        source = (CEREBELLUM_ROOT / "motion" / relative).read_text(encoding="utf-8")
        for lineno, line in enumerate(source.splitlines(), 1):
            for literal, pattern in patterns:
                assert pattern.search(line) is None, (
                    f"{relative}:{lineno} 出现服务名字面量 {literal}：{line.strip()}")


def test_binding_layer_owns_the_service_literals():
    source = (CEREBELLUM_ROOT / "bindings" / "vendor_task.py"
              ).read_text(encoding="utf-8")
    for literal in MIGRATION_BASELINE.values():
        assert literal in source, literal


def test_machine_without_task_services_yields_empty_table():
    """gateway-http 只绑了运动/夹爪/相机 ⇒ 任务服务族空表（不是报错）。"""
    assert vendor_task.task_services("gateway-http") == {}


def test_registry_failure_falls_back_and_warns(monkeypatch):
    warnings: list[str] = []
    monkeypatch.setattr(vendor_task, "registry_mod", None)
    assert vendor_task.task_services(warn=warnings.append) == MIGRATION_BASELINE
    assert warnings and "[channel-layer]" in warnings[0]


def test_empty_result_warns(monkeypatch):
    warnings: list[str] = []
    assert vendor_task.task_services("gateway-http", warn=warnings.append) == {}
    assert warnings and "没有任何 service 绑定" in warnings[0]


# ── 纪律门 ─────────────────────────────────────────────────────────────────

def test_kind_mismatch_is_rejected():
    profile = registry_mod.load_machine_profile("desktop")
    registry = registry_mod.load_registry()
    registry["channels"]["task.vendor"]["kind"] = "pose"
    table = registry_mod.resolve_channels(profile, registry)
    with pytest.raises(registry_mod.ProfileError) as excinfo:
        vendor_task.validate_task_bindings(profile, table)
    assert "kind" in str(excinfo.value)


def test_direction_mismatch_is_rejected():
    profile = registry_mod.load_machine_profile("desktop")
    registry = registry_mod.load_registry()
    registry["channels"]["task.current_info"]["direction"] = "out"
    table = registry_mod.resolve_channels(profile, registry)
    with pytest.raises(registry_mod.ProfileError) as excinfo:
        vendor_task.validate_task_bindings(profile, table)
    assert "direction" in str(excinfo.value)


def test_topic_binding_on_a_service_channel_is_rejected():
    profile = registry_mod.load_machine_profile("desktop")
    registry = registry_mod.load_registry()
    profile = dict(profile)
    bindings = dict(profile["bindings_channels"])
    bindings["task.vendor"] = {"owner": "vendor", "topic": "/tasks"}
    profile["bindings_channels"] = bindings
    table = registry_mod.resolve_channels(profile, registry)
    with pytest.raises(registry_mod.ProfileError) as excinfo:
        vendor_task.validate_task_bindings(profile, table)
    assert "service 形式" in str(excinfo.value)


def test_registry_declares_the_three_service_channels():
    """规范里必须登记这三条通道（否则"服务名"又变回代码事实）。"""
    registry = registry_mod.load_registry()
    for channel in vendor_task.TASK_SERVICES.values():
        assert channel in registry["channels"], channel
