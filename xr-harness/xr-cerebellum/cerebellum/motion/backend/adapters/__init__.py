"""XR Harness 执行适配器注册表（M3 第一片）。

## 这个包解决什么

`machine_profiles/<id>/profile.yaml` 里的 `actuator.adapter` 曾经**只是注释**：
motion 起服务时只认 `CEREBELLUM_MOTION_BACKEND` 环境变量，档案写 `adapter: mock`
也照样起 `vendor_sdk`。于是"切换 system0 也就是切换桥接器"在**执行侧**是假的
——换档案不会换适配器。

现在适配器名有唯一解析顺序（见 `resolve_adapter_name`），档案是权威默认值，
环境/命令行是显式覆盖，**未实现的适配器明确报错**而不是悄悄回落。

## 目录结构（M3 逐步落地）

```
adapters/
  __init__.py     ← 注册表 + 名字解析（本文件）
  vendor_sdk.py   ← 厂商 SDK 适配器：**它的构造 + 那组 CEREBELLUM_* 配置**
  mock.py         ← CI/回环适配器
  legacy.py       ← 上游 robocontrol 兼容适配器
```

**构造入口已收拢**（M3 第三片）：`build_backend()` / `build_record_backend()` 直接
让各适配器模块自己造，`server.py` 不再持有 if/elif 分支与那组`CEREBELLUM_*` 配置常量。
各适配器内部的 mixin（4000+ 行）仍在 `backend/*.py`，它们的搬迁是后续可选整理——
**外部契约（注册表 / 解析顺序 / 构造入口）已经稳定**。

## 不变式

- 注册表里每个适配器都必须能被 `build_backend()` 构造（一致性子套件守门）；
- `implemented: False` 的适配器**只允许被档案声明为 planned**，起服务时明确报错；
- 解析结果必须**打印**（谁覆盖了谁，日志里一眼可见）。
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

# 通道层（L1.5 叶子包）在 cerebellum/ 根下；motion 进程 sys.path 只有 motion/。
_BINDINGS_ROOT = str(Path(__file__).resolve().parents[3])
if _BINDINGS_ROOT not in sys.path:
    sys.path.insert(0, _BINDINGS_ROOT)

try:
    from bindings import registry as _bindings_registry
    _BINDINGS_ERROR = ""
except Exception as _exc:  # noqa: BLE001
    _bindings_registry = None
    _BINDINGS_ERROR = f"{type(_exc).__name__}: {_exc}"

__all__ = [
    "AdapterSpec",
    "ADAPTERS",
    "adapter_names",
    "list_adapters",
    "build_backend",
    "build_record_backend",
    "resolve_adapter_name",
    "takeover_actuator_name",
    "profile_adapter",
]

BACKEND_ENV = "CEREBELLUM_MOTION_BACKEND"
TAKEOVER_ENV = "CEREBELLUM_MOTION_TAKEOVER_ACTUATOR"

# 接管执行通路（遥操/接管走哪条路）——与 profile 的 actuator.takeover_actuator 对应。
TAKEOVER_ACTUATORS = ("databridge", "bridge")


@dataclass(frozen=True)
class AdapterSpec:
    """一个执行适配器的声明（注册表条目）。

    `implemented=False` 表示"档案可以先声明、实现还没到"——这种适配器**不允许**
    被 `resolve_adapter_name()` 解析成功（起服务时明确报错），只允许在演练里被看到。
    """

    name: str
    label: str
    module: str
    requires_hardware: bool
    implemented: bool = True
    takeover_actuators: tuple[str, ...] = TAKEOVER_ACTUATORS
    notes: str = ""


ADAPTERS: dict[str, AdapterSpec] = {
    "vendor_sdk": AdapterSpec(
        name="vendor_sdk",
        label="厂商 SDK 直连（gRPC :50051 + ROS2）",
        module="backend.adapters.vendor_sdk",
        requires_hardware=True,
        notes="使用厂商 SDK 的 Desktop 适配器；构造代码仍在 backend/。",
    ),
    "mock": AdapterSpec(
        name="mock",
        label="模拟机（无硬件，CI/回环）",
        module="backend.adapters.mock",
        requires_hardware=False,
        notes="CI 与换机器演练用；不连任何硬件。",
    ),
    "robocontrol": AdapterSpec(
        name="robocontrol",
        label="上游 robocontrol 后端（兼容）",
        module="backend.adapters.legacy",
        requires_hardware=True,
        notes="历史兼容后端，保留但非部署路径。",
    ),
    "http_gateway": AdapterSpec(
        name="http_gateway",
        label="HTTP 网关机（演练档案 gateway-http 声明的适配器）",
        module="backend.adapters.http_gateway",
        requires_hardware=True,
        implemented=False,
        notes="M3 交付物：把网关的指令接口实现成 RobotBackend。未实现 ⇒ 起服务明确报错。",
    ),
}


def adapter_names(*, implemented_only: bool = False) -> list[str]:
    return sorted(
        name for name, spec in ADAPTERS.items()
        if spec.implemented or not implemented_only
    )


def list_adapters() -> list[dict]:
    """给日志/自检/演练用的适配器清单（不含实现细节）。"""
    return [
        {
            "name": spec.name,
            "label": spec.label,
            "module": spec.module,
            "implemented": spec.implemented,
            "requires_hardware": spec.requires_hardware,
            "takeover_actuators": list(spec.takeover_actuators),
            "notes": spec.notes,
        }
        for spec in (ADAPTERS[name] for name in adapter_names())
    ]


def profile_adapter(profile_id: str | None = None) -> tuple[str, str, str]:
    """读机器档案里的执行适配器声明 → `(adapter, status, machine_id)`。

    `status` 取自 `actuator.adapter_status`（缺省 `implemented`）。读不到档案时
    返回 `("", "", "")`——调用方决定怎么报（不在这里猜默认值）。
    """
    if _bindings_registry is None:
        return "", "", ""
    profile = _bindings_registry.load_machine_profile(profile_id)
    actuator = profile.get("actuator") or {}
    return (
        str(actuator.get("adapter") or "").strip(),
        str(actuator.get("adapter_status") or "implemented").strip() or "implemented",
        str(profile.get("id") or ""),
    )


def _validate(name: str, *, source: str) -> str:
    spec = ADAPTERS.get(name)
    if spec is None:
        raise ValueError(
            f"{source} 指定了未注册的执行适配器 {name!r}——"
            f"可用: {', '.join(adapter_names())}"
            f"（在 motion/backend/adapters/__init__.py 的 ADAPTERS 里登记）")
    if not spec.implemented:
        raise ValueError(
            f"{source} 指定的执行适配器 {name!r} 尚未实现：{spec.notes}——"
            f"已实现的: {', '.join(adapter_names(implemented_only=True))}")
    return name


def resolve_adapter_name(
    explicit: str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    profile_id: str | None = None,
) -> str:
    """解析执行适配器名（**唯一入口**）。

    优先级（高 → 低），每一步都打印出来，不静默：

      1. 命令行 `--backend`（显式参数）；
      2. 环境变量 `CEREBELLUM_MOTION_BACKEND`（站点覆盖）；
      3. **机器档案** `actuator.adapter`（"换 system0 就是换这里"）；
      4. 无 —— 明确报错（不猜默认值）。

    档案读不到时**不**拒绝启动：厂商栈仍是现实，起不来比少一层声明更糟。此时打印
    一行明确的 ERROR 并退回 `vendor_sdk`，把这层降级摆在日志里。
    """
    env = environ if environ is not None else os.environ
    if explicit:
        chosen = _validate(str(explicit).strip(), source="--backend")
        print(f"[adapters] 执行适配器={chosen}（来源：命令行 --backend）", flush=True)
        return chosen

    env_value = str(env.get(BACKEND_ENV, "")).strip()
    if env_value:
        chosen = _validate(env_value, source=BACKEND_ENV)
        print(f"[adapters] 执行适配器={chosen}（来源：环境 {BACKEND_ENV}）", flush=True)
        return chosen

    if _bindings_registry is not None:
        try:
            declared, status, machine = profile_adapter(profile_id)
        except Exception as exc:  # noqa: BLE001 - 档案坏了不拦启动，但要喊出来
            print(
                f"[adapters] 读机器档案失败（{type(exc).__name__}: {exc}）——"
                f"退回 vendor_sdk；请检查 machine_profiles/", flush=True)
            return "vendor_sdk"
        if declared:
            if status == "planned":
                raise ValueError(
                    f"机器档案 {machine} 的执行适配器 {declared!r} 标记为 planned"
                    f"（实现未到）——要么把 adapters/{declared}.py 写出来并登记，"
                    f"要么换一台已实现的机器："
                    f"{', '.join(adapter_names(implemented_only=True))}")
            chosen = _validate(declared, source=f"机器档案 {machine}")
            print(
                f"[adapters] 执行适配器={chosen}"
                f"（来源：机器档案 {machine} · {_bindings_registry.MACHINE_ENV}）",
                flush=True)
            return chosen

    print(
        f"[adapters] 没有解析出执行适配器（{BACKEND_ENV} 未设、档案未声明）——"
        f"退回 vendor_sdk（现网默认）；可用: {', '.join(adapter_names())}",
        flush=True)
    return "vendor_sdk"


def takeover_actuator_name(
    *,
    environ: Mapping[str, str] | None = None,
    profile_id: str | None = None,
) -> str:
    """解析接管执行通路：环境变量 > 档案 `actuator.takeover_actuator` > `databridge`。

    与执行适配器同一个纪律：档案是默认值、环境是显式覆盖、非法值明确报错。
    """
    env = environ if environ is not None else os.environ
    raw = str(env.get(TAKEOVER_ENV, "")).strip().lower()
    if raw:
        if raw in ("bridge", "python", "local"):
            return "bridge"
        if raw == "databridge":
            return "databridge"
        raise ValueError(
            f"{TAKEOVER_ENV}={raw!r} 非法（可选: databridge / bridge）")
    if _bindings_registry is not None:
        try:
            profile = _bindings_registry.load_machine_profile(profile_id)
            declared = str((profile.get("actuator") or {}).get(
                "takeover_actuator") or "").strip().lower()
        except Exception:  # noqa: BLE001 - 档案不可用则走内置默认
            declared = ""
        if declared in TAKEOVER_ACTUATORS:
            return declared
    return "databridge"


def build_backend(name: str, **overrides: Any) -> Any:
    """构造适配器实例（**唯一构造入口**）。

    各适配器的构造代码在 `adapters/<name>.py` 里，`server.py` 不再持有 if/elif 分支
    ——"注册表里的名字"与"真实能构造出来的东西"由本函数保证一一对应（一致性子套件守这条）。
    """
    spec = _spec_for(name)
    module = _import_adapter_module(spec.module)
    return module.create_backend(**overrides)


def build_record_backend(name: str, backend: Any = None, **overrides: Any) -> Any:
    """构造该适配器的录制后端（native / ros2 / mock 的选择在适配器内部）。"""
    spec = _spec_for(name)
    module = _import_adapter_module(spec.module)
    return module.create_record_backend(backend, **overrides)


def _spec_for(name: str) -> AdapterSpec:
    spec = ADAPTERS.get(str(name))
    if spec is None:
        raise ValueError(f"未注册的执行适配器: {name!r}")
    if not spec.implemented:
        raise NotImplementedError(f"执行适配器 {name!r} 尚未实现：{spec.notes}")
    return spec


def _import_adapter_module(dotted: str) -> Any:
    """把 `backend.adapters.vendor_sdk` 这类点分路径 import 成模块对象。"""
    import importlib  # noqa: PLC0415

    return importlib.import_module(dotted)

