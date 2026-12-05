"""执行适配器一致性套件（M3 第一片；门禁步骤 6/6）。

适配器注册表（`motion/backend/adapters/`）是"换 system0 = 换适配器"的落点。它必须
满足三条不变式，本文件逐条钉住：

1. **注册表 != 装饰**：每个 `implemented` 的适配器都能真的被构造出来（`mock` 无硬件
   可实测；需要硬件的只验构造入口存在、参数可接受，不连机器人）；
2. **档案不能声明不存在的适配器**：所有 `machine_profiles/*/profile.yaml` 的
   `actuator.adapter` 要么在注册表里且已实现，要么显式标 `adapter_status: planned`；
3. **解析顺序固定且不静默**：命令行 > 环境变量 > 档案 > 明确报错/带日志的兜底；
   未实现/未注册的名字**必须报错**，绝不悄悄换成 vendor_sdk。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

CEREBELLUM_ROOT = Path(__file__).resolve().parents[2]
MOTION_DIR = CEREBELLUM_ROOT / "motion"
for path in (str(CEREBELLUM_ROOT), str(MOTION_DIR)):
    if path not in sys.path:
        sys.path.insert(0, path)

from backend import adapters  # noqa: E402
from bindings import registry as bindings_registry  # noqa: E402


# ── 1. 注册表与真实构造一致 ────────────────────────────────────────────────

def test_registry_is_not_empty():
    assert adapters.adapter_names()
    assert "vendor_sdk" in adapters.adapter_names()
    assert "mock" in adapters.adapter_names()


def test_every_adapter_declares_required_metadata():
    for entry in adapters.list_adapters():
        assert entry["name"], entry
        assert entry["label"], entry
        assert entry["module"], entry
        assert isinstance(entry["implemented"], bool)
        assert isinstance(entry["requires_hardware"], bool)
        for actuator in entry["takeover_actuators"]:
            assert actuator in adapters.TAKEOVER_ACTUATORS, entry


# `RobotBackend` Protocol（motion/backend/core.py）要求的接口面。适配器一致性
# 的第一条就是"注册表里的东西真的实现了这个面"，而不是只有一个名字。
REQUIRED_BACKEND_METHODS = (
    "begin_control", "end_control", "get_state", "get_rgb_obs", "get_obs",
    "send_end_pose", "send_arm_end_pose", "send_grippers", "close",
)

# 注册表名 → backend 包里的类（M3 后半把构造搬进 adapters/ 后，这张表可以删）。
_CLASS_BY_ADAPTER = {
    "vendor_sdk": "VendorSdkBackend",
    "mock": "MockBackend",
    "robocontrol": "RobocontrolBackend",
}


def test_mock_adapter_is_constructible_without_hardware():
    """无硬件适配器必须真的能起来——CI 与演练全靠它。"""
    backend = adapters.build_backend("mock")
    try:
        assert backend.name
        for method in REQUIRED_BACKEND_METHODS:
            assert callable(getattr(backend, method, None)), method
    finally:
        backend.close()


def test_every_implemented_adapter_satisfies_the_backend_surface():
    """需要硬件的适配器不连机器人，但必须**结构上**满足 RobotBackend 面。"""
    for entry in adapters.list_adapters():
        if not entry["implemented"]:
            continue
        backend_cls = getattr(
            __import__("backend", fromlist=["_"]), _CLASS_BY_ADAPTER[entry["name"]])
        for method in REQUIRED_BACKEND_METHODS:
            assert callable(getattr(backend_cls, method, None)), (
                f"{entry['name']} 缺 RobotBackend 方法 {method}")



def test_adapter_module_paths_point_at_existing_modules():
    """注册表里的 module 必须真实存在（写错路径 = 声明与实现脱节）。"""
    for entry in adapters.list_adapters():
        spec = adapters.ADAPTERS[entry["name"]]
        if not spec.implemented:
            continue
        module_path = MOTION_DIR / (spec.module.replace(".", "/") + ".py")
        package_path = MOTION_DIR / spec.module.replace(".", "/") / "__init__.py"
        assert module_path.is_file() or package_path.is_file(), spec.module


def test_build_backend_rejects_unregistered_name():
    with pytest.raises(ValueError) as excinfo:
        adapters.build_backend("no_such_adapter")
    assert "未注册" in str(excinfo.value)


def test_build_backend_rejects_unimplemented_adapter():
    with pytest.raises(NotImplementedError) as excinfo:
        adapters.build_backend("http_gateway")
    assert "尚未实现" in str(excinfo.value)


# ── 2. 档案声明与注册表对齐 ────────────────────────────────────────────────

def _profiles() -> list[tuple[str, str, str]]:
    rows = []
    for profile_id in bindings_registry.list_machine_profiles():
        profile = bindings_registry.load_machine_profile(profile_id)
        actuator = profile.get("actuator") or {}
        rows.append((
            profile_id,
            str(actuator.get("adapter") or ""),
            str(actuator.get("adapter_status") or "implemented"),
        ))
    return rows


def test_every_profile_adapter_is_registered_or_planned():
    for profile_id, adapter, status in _profiles():
        assert adapter, f"{profile_id} 未声明 actuator.adapter"
        spec = adapters.ADAPTERS.get(adapter)
        if status == "planned":
            assert spec is not None, f"{profile_id} 声明了未注册的 {adapter}"
            assert spec.implemented is False, (
                f"{profile_id} 把已实现的 {adapter} 标成 planned（多此一举）")
            continue
        assert spec is not None, f"{profile_id} 声明了未注册的 {adapter}"
        assert spec.implemented, f"{profile_id} 声明的 {adapter} 尚未实现，应标 planned"


def test_mock_profile_uses_the_mock_adapter():
    profile = bindings_registry.load_machine_profile("mock")
    assert profile["actuator"]["adapter"] == "mock"


def test_profile_takeover_actuator_is_known():
    for profile_id in bindings_registry.list_machine_profiles():
        profile = bindings_registry.load_machine_profile(profile_id)
        declared = str((profile.get("actuator") or {}).get(
            "takeover_actuator") or "")
        if declared:
            assert declared in adapters.TAKEOVER_ACTUATORS, profile_id


# ── 3. 解析顺序 ────────────────────────────────────────────────────────────

def test_explicit_cli_wins():
    assert adapters.resolve_adapter_name("mock") == "mock"


def test_env_overrides_profile(monkeypatch):
    monkeypatch.setenv("CEREBELLUM_MOTION_BACKEND", "mock")
    assert adapters.resolve_adapter_name(None) == "mock"


def test_profile_is_the_default_source(monkeypatch):
    """没有命令行/环境覆盖时，**档案**说了算——这就是"换 system0 换适配器"。"""
    monkeypatch.delenv("CEREBELLUM_MOTION_BACKEND", raising=False)
    assert adapters.resolve_adapter_name(None) == "vendor_sdk"      # desktop
    assert adapters.resolve_adapter_name(None, profile_id="mock") == "mock"


def test_explicit_beats_env(monkeypatch):
    monkeypatch.setenv("CEREBELLUM_MOTION_BACKEND", "mock")
    assert adapters.resolve_adapter_name("vendor_sdk") == "vendor_sdk"


def test_unregistered_name_in_env_is_an_error_not_a_fallback(monkeypatch):
    monkeypatch.setenv("CEREBELLUM_MOTION_BACKEND", "typo_backend")
    with pytest.raises(ValueError) as excinfo:
        adapters.resolve_adapter_name(None)
    assert "未注册" in str(excinfo.value)


def test_planned_profile_adapter_is_an_explicit_error():
    """gateway-http 声明 http_gateway 且标 planned ⇒ 起服务时必须明确报错。"""
    with pytest.raises(ValueError) as excinfo:
        adapters.resolve_adapter_name(None, profile_id="gateway-http")
    message = str(excinfo.value)
    assert "planned" in message
    assert "gateway-http" in message


def test_profile_read_failure_falls_back_with_a_loud_log(monkeypatch, capsys):
    """档案不可用时不拒绝启动（厂商栈仍是现实），但必须把降级摆在日志里。"""
    monkeypatch.delenv("CEREBELLUM_MOTION_BACKEND", raising=False)
    monkeypatch.setattr(adapters, "_bindings_registry", None)
    assert adapters.resolve_adapter_name(None) == "vendor_sdk"
    out = capsys.readouterr().out
    assert "[adapters]" in out and "档案" in out


# ── 4. 接管执行通路 ────────────────────────────────────────────────────────

def test_takeover_actuator_defaults_to_databridge(monkeypatch):
    monkeypatch.delenv("CEREBELLUM_MOTION_TAKEOVER_ACTUATOR", raising=False)
    assert adapters.takeover_actuator_name() == "databridge"


def test_takeover_actuator_env_override(monkeypatch):
    for raw, expected in (("bridge", "bridge"), ("python", "bridge"),
                          ("local", "bridge"), ("databridge", "databridge")):
        monkeypatch.setenv("CEREBELLUM_MOTION_TAKEOVER_ACTUATOR", raw)
        assert adapters.takeover_actuator_name() == expected


def test_takeover_actuator_invalid_value_is_an_error(monkeypatch):
    monkeypatch.setenv("CEREBELLUM_MOTION_TAKEOVER_ACTUATOR", "yes")
    with pytest.raises(ValueError) as excinfo:
        adapters.takeover_actuator_name()
    assert "非法" in str(excinfo.value)


def test_takeover_actuator_comes_from_profile_when_env_unset(monkeypatch):
    monkeypatch.delenv("CEREBELLUM_MOTION_TAKEOVER_ACTUATOR", raising=False)
    # mock 档案声明 takeover_actuator: bridge
    assert adapters.takeover_actuator_name(profile_id="mock") == "bridge"


def test_teleop_mixin_uses_the_resolver(monkeypatch):
    """motion 侧的接管通路必须走解析器（否则档案声明又是装饰）。"""
    from backend.teleop_mixin import TeleopMixin

    monkeypatch.setenv("CEREBELLUM_MOTION_TAKEOVER_ACTUATOR", "bridge")
    assert TeleopMixin._takeover_actuator_mode() == "bridge"
    monkeypatch.setenv("CEREBELLUM_MOTION_TAKEOVER_ACTUATOR", "databridge")
    assert TeleopMixin._takeover_actuator_mode() == "databridge"


def test_teleop_mixin_falls_back_safely_on_bad_value(monkeypatch, capsys):
    from backend.teleop_mixin import TeleopMixin

    monkeypatch.setenv("CEREBELLUM_MOTION_TAKEOVER_ACTUATOR", "yes")
    assert TeleopMixin._takeover_actuator_mode() == "databridge"
    assert "接管执行通路解析失败" in capsys.readouterr().out


# ── 4b. 调度优先级跟着"谁在驱动机械臂"走（§9.13）────────────────────────────

def _priority_target(monkeypatch, capsys, actuator):
    """跑一遍 `_apply_control_priority()`，返回它给 os.nice 的值（没调 = None）。"""
    import server  # noqa: PLC0415

    monkeypatch.delenv("CEREBELLUM_MOTION_CONTROL_NICE", raising=False)
    monkeypatch.setattr(adapters, "takeover_actuator_name", lambda *a, **k: actuator)
    calls = []
    monkeypatch.setattr(server.os, "nice", lambda value=0: calls.append(value) or 0)
    server._apply_control_priority()
    return (calls[0] if calls else None), capsys.readouterr().out


def test_databridge_takeover_does_not_raise_our_priority(monkeypatch, capsys):
    """厂商驱动时**不抬**我们的优先级：观测线程不该抢厂商的相机/推流 CPU。"""
    applied, out = _priority_target(monkeypatch, capsys, "databridge")
    assert applied is None
    assert "接管通路=databridge" in out


def test_bridge_takeover_still_raises_our_priority(monkeypatch, capsys):
    """我们自己驱动时保持 -5（2026-09-11 的掉帧现场不能回退）。"""
    applied, out = _priority_target(monkeypatch, capsys, "bridge")
    assert applied == -5
    assert "控制线优先" in out


def test_explicit_nice_env_wins_over_the_profile(monkeypatch):
    import server  # noqa: PLC0415

    monkeypatch.setattr(adapters, "takeover_actuator_name",
                        lambda *a, **k: pytest.fail("显式设置时不该去解析档案"))
    calls = []
    monkeypatch.setattr(server.os, "nice", lambda value=0: calls.append(value) or 0)
    monkeypatch.setenv("CEREBELLUM_MOTION_CONTROL_NICE", "-7")
    server._apply_control_priority()
    assert calls == [-7]


def test_unreadable_profile_keeps_the_safe_default(monkeypatch, capsys):
    """档案读不到时按"我们自己驱动"处理（宁可我们优先，不可控制掉帧）。"""
    import server  # noqa: PLC0415

    monkeypatch.delenv("CEREBELLUM_MOTION_CONTROL_NICE", raising=False)

    def boom(*_a, **_k):
        raise RuntimeError("no profile")

    monkeypatch.setattr(adapters, "takeover_actuator_name", boom)
    calls = []
    monkeypatch.setattr(server.os, "nice", lambda value=0: calls.append(value) or 0)
    server._apply_control_priority()
    assert calls == [-5]
    assert "接管通路解析失败" in capsys.readouterr().out


# ── 5. 构造入口真的能把运行时接起来 ────────────────────────────────────────

def test_build_runtime_wires_the_mock_adapter():
    """**端到端构造**：`server.build_runtime("mock")` 必须真的起得来。

    真机冒烟测抓到的坑：适配器模块写在 `backend/adapters/` 下，`record_backend`
    却是 motion/ 的顶层模块——`from ... import` 会越过顶层包。单测只 import 模块
    查不出这种错，必须真的**构造一次**。
    """
    import server

    controller, recorder = server.build_runtime("mock", None, None)
    try:
        assert controller.backend.name == "mock"
        assert controller.config is not None
        assert recorder is not None
    finally:
        try:
            recorder.close()
        finally:
            controller.backend.close()


def test_build_backend_and_record_backend_are_the_same_entry():
    """构造入口只有一条：`adapters.build_backend` / `build_record_backend`。

    server.py 里不许再出现按适配器名分叉的 if/elif（那等于第二份构造逻辑）。
    """
    source = (MOTION_DIR / "server.py").read_text(encoding="utf-8")
    assert 'if backend_name == "vendor_sdk"' not in source
    assert 'elif backend_name == "mock"' not in source
    assert 'elif backend_name == "robocontrol"' not in source
    # 配置常量也已搬走（server 不再持有 CEREBELLUM_* 调参）
    assert "DEFAULT_NATIVE_SDK_ADDR" not in source
    assert "DEFAULT_STATE_SOURCE" not in source


def test_adapter_modules_expose_both_factories():
    for entry in adapters.list_adapters():
        if not entry["implemented"]:
            continue
        spec = adapters.ADAPTERS[entry["name"]]
        module = adapters._import_adapter_module(spec.module)
        assert callable(getattr(module, "create_backend", None)), entry["name"]
        assert callable(getattr(module, "create_record_backend", None)), entry["name"]
