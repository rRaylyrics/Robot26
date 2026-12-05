#!/usr/bin/env python3
"""状态族的**影分身比对**（shadow）：旧的 ROS2 读口仍是权威，总线并行读、逐拍比对。

## 为什么需要它

D4 迁移安全阀的落地件：状态通道换到通道层之前，必须先证明"两条路读出来的东西逐拍
一致"。`Ros2StateReader` 每次 `get_state()` 组装完 `RobotStateData` 之后，把同一拍交给
这里，由 `bindings/bus.py` 的 `compare()` 与总线读到的值比一比，记账到
`bus.metrics()` / `bus.shadow_ok()`。

## 三档（`CEREBELLUM_BUS_STATE`）

| 值 | 行为 |
|---|---|
| `off`（缺省） | **不创建任何对象**（`from_env()` 返回 None）——现有行为逐字不变 |
| `shadow` | 建总线（8 条从臂状态通道各一条额外 DDS 订阅）+ 逐拍比对，只记账不影响数据 |
| `on` | 同上，但语义上通道层已是权威数据源（消费方仍可继续用旧读口，直到真正切换） |

## 铁律

- **比对路径绝不许影响权威路径**：任何异常都被吞掉并计数，`get_state()` 照常返回；
- **零比对不算达标**：`bus.shadow_ok()` 会拒绝"没比过"的族；
- 比对内容含数值（容差 1e-6）+ 旧链的时间戳语义（`timestamp_source`）留痕，速率由
  `bus.metrics()` 的 compared 计数体现。
"""

from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Mapping

# 通道层（L1.5 叶子包）在 cerebellum/ 根下；motion 进程 sys.path 只有 motion/。
_BINDINGS_ROOT = str(Path(__file__).resolve().parents[2])
if _BINDINGS_ROOT not in sys.path:
    sys.path.insert(0, _BINDINGS_ROOT)

from bindings import open_bus  # noqa: E402
from bindings.bus import BUS_ENV_PREFIX, family_of  # noqa: E402
from bindings import vendor_state  # noqa: E402

__all__ = [
    "STATE_FAMILY",
    "StateShadow",
    "state_channel_values",
    "state_channel_table_lines",
]

STATE_FAMILY = "state"
_LOG_EVERY = 200

# `state_channel_values()` 能造出值的通道（静态事实）。主臂 4 条同属状态族，但它们由
# 遥操输入侧读、不在 `RobotStateData` 里——`missing()` 必须如实把它们列出来，
# 而不是拿空拍去推（那会把 8 条从臂通道也误报成没覆盖）。
_COVERED_CHANNELS = frozenset(
    [f"arm.{side}.{kind}" for side in ("left", "right")
     for kind in ("pose", "joints", "wrench")]
    + [f"gripper.{side}.opening" for side in ("left", "right")]
)


def state_channel_values(state: Any) -> dict[str, Any]:
    """`RobotStateData` → 本拍各规范通道的值（形状与 `bindings/decoders.py` 一致）。

    只覆盖 `Ros2StateReader` 真正读的 8 条从臂通道；`master_arm.*` /
    `master_gripper.*` 同属状态族，但它们由遥操输入侧读、不在本拍里，故不在这里
    造值（凭空补一个假值去比对等于自己骗自己）。
    """
    values: dict[str, Any] = {}
    for side in ("left", "right"):
        arm = getattr(state, side, None)
        if arm is None:
            continue
        end_pose = list(getattr(arm, "end_pose", None) or [])
        if len(end_pose) >= 7:
            values[f"arm.{side}.pose"] = {
                "x": float(end_pose[0]), "y": float(end_pose[1]),
                "z": float(end_pose[2]), "qx": float(end_pose[3]),
                "qy": float(end_pose[4]), "qz": float(end_pose[5]),
                "qw": float(end_pose[6]),
            }
        values[f"arm.{side}.joints"] = {
            "pos": [float(v) for v in getattr(arm, "joints_pos", None) or []],
            "vel": [float(v) for v in getattr(arm, "joints_vel", None) or []],
            "cur": [float(v) for v in getattr(arm, "joints_cur", None) or []],
        }
        wrench = list(getattr(arm, "wrench_local", None) or [])
        if len(wrench) >= 6:
            values[f"arm.{side}.wrench"] = {
                "fx": float(wrench[0]), "fy": float(wrench[1]),
                "fz": float(wrench[2]), "tx": float(wrench[3]),
                "ty": float(wrench[4]), "tz": float(wrench[5]),
            }
        values[f"gripper.{side}.opening"] = float(getattr(arm, "gripper", 0.0))
    return values


def _readable_state_channels(bus) -> dict[str, dict]:
    """状态族里**方向为 in（我们读）**的通道 → 规范+绑定合并信息。

    `arm.*.pose_cmd` / `gripper.*.cmd` 的前缀也落在状态族，但它们是 out 通道，
    "本拍没比对"对它们没有意义——表格与 coverage 都只该看 in 通道。
    """
    result: dict[str, dict] = {}
    for name in bus.channel_bindings(STATE_FAMILY):
        spec = bus.channel_spec(name)
        if str(spec.get("direction") or "") != "in":
            continue
        result[name] = {**spec, "target": (
            spec.get("binding") or {}).get("topic")
            or (spec.get("binding") or {}).get("service")
            or "(internal)"}
    return result


def state_channel_table_lines(bus) -> list[str]:
    """启动日志用：状态族**读通道**表（通道 → kind/速率 → 话题）。"""
    lines: list[str] = []
    for name, info in sorted(_readable_state_channels(bus).items()):
        lines.append(
            f"  {name:<28} kind={str(info.get('kind') or '-'):<16} "
            f"rate={str(info.get('rate_hz') or '-'):>4}Hz  {info['target']}"
        )
    for name, reason in sorted(bus.unavailable().items()):
        if family_of(name) != STATE_FAMILY:
            continue
        if str((bus.channel_spec(name) or {}).get("direction") or "") != "in":
            continue
        lines.append(f"  {name:<28} [不可用] {reason}")
    return lines


class StateShadow:
    """状态族的 shadow/on 运行件（`off` 时不构造，见 `from_env`）。"""

    def __init__(self, bus, *, tolerance: float | None = None,
                 environ: Mapping[str, str] | None = None):
        self._bus = bus
        # `None` ⇒ 交给总线按规范 kind 取"一拍抖动"容差（真机实测：1e-6 在 200Hz+
        # 上必然报偏差——两条独立订阅读的是不同 DDS 样本）。显式传值则覆盖。
        self._tolerance = None if tolerance is None else float(tolerance)
        self._environ = environ if environ is not None else os.environ
        self._lock = threading.Lock()
        self._compared = 0
        self._mismatched = 0
        self._errors = 0
        self._skipped = 0
        self._last_log = 0.0
        self._closed = False

    # ---- 构造 ----
    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None,
                 *, profile_id: str | None = None) -> "StateShadow | None":
        """按 `CEREBELLUM_BUS_STATE` 决定要不要建；`off`/缺省返回 `None`。

        未知取值由 `bindings.bus.family_mode()` 明确报错（不静默当 off）。
        """
        env = environ if environ is not None else os.environ
        mode = str(env.get(f"{BUS_ENV_PREFIX}{STATE_FAMILY.upper()}", "")).strip().lower()
        if mode in ("", "off"):
            return None
        bus = open_bus(profile_id, environ=env, node_name="xr_harness_state_shadow")
        return cls(bus, environ=env)

    @property
    def bus(self):
        return self._bus

    def mode(self) -> str:
        return self._bus.modes().get(STATE_FAMILY, "off")

    # ---- 比对 ----
    def compare_state(self, state: Any) -> dict:
        """比对一拍；**绝不抛异常**（权威链路优先）。返回本拍小结。"""
        if self._closed:
            return {"status": "closed"}
        values = state_channel_values(state)
        stamp = int(getattr(state, "timestamp_unix_ms", 0) or 0)
        source = str(getattr(state, "timestamp_source", "") or "")
        matched = mismatched = errors = skipped = 0
        for channel, value in values.items():
            try:
                result = self._bus.compare(
                    channel, value, tolerance=self._tolerance,
                    legacy_timestamp_ms=stamp, legacy_source=source)
            except Exception as exc:  # noqa: BLE001 - 比对坏了不许影响 get_state
                errors += 1
                self._log_once(force=True, extra=f"compare 异常: {type(exc).__name__}: {exc}")
                continue
            status = result.get("status")
            if status == "match":
                matched += 1
            elif status == "mismatch":
                mismatched += 1
                self._log_once(force=True, extra=(
                    f"偏差 {channel}: 旧链={_brief(value)} 总线={_brief(result.get('bus'))}"))
            elif status == "error":
                errors += 1
            else:
                skipped += 1
        with self._lock:
            self._compared += len(values)
            self._mismatched += mismatched
            self._errors += errors
            self._skipped += skipped
        self._log_once()
        return {"compared": len(values), "matched": matched,
                "mismatched": mismatched, "errors": errors, "skipped": skipped}

    def missing(self) -> dict:
        """本拍没覆盖到的**状态族读通道**（例如主臂 4 条）——"别假装比全了"。

        覆盖集合是**静态**的（`state_channel_values()` 能造出哪些通道值是代码事实），
        不能拿空拍去推——那会把 8 条从臂通道也误报成没覆盖。out 通道
        （`arm.*.pose_cmd` 等）压根不该出现在这里。
        """
        return {
            name: "未在本拍比对（由遥操输入侧读取）"
            for name in _readable_state_channels(self._bus)
            if name not in _COVERED_CHANNELS
        }

    def stats(self) -> dict:
        with self._lock:
            local = {
                "compared": self._compared,
                "mismatched": self._mismatched,
                "errors": self._errors,
                "skipped": self._skipped,
            }
        ok, problems = self._bus.shadow_ok()
        return {
            "mode": self.mode(),
            "machine": self._bus.machine_id,
            "tolerance": self._tolerance,
            "local": local,
            "bus": self._bus.metrics(),
            "shadow_ok": ok,
            "problems": problems,
        }

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._bus.close()
        except Exception:  # noqa: BLE001
            pass

    # ---- 日志 ----
    def _log_once(self, *, force: bool = False, extra: str = "") -> None:
        now = time.monotonic()
        with self._lock:
            if not force and now - self._last_log < 5.0:
                return
            self._last_log = now
            compared, mismatched, errors = self._compared, self._mismatched, self._errors
        line = (f"[state-shadow] mode={self.mode()} 比对 {compared} 拍 "
                f"偏差 {mismatched} 读失败 {errors}")
        if extra:
            line += f" | {extra}"
        print(line, flush=True)


def _brief(value: Any, limit: int = 6) -> str:
    if isinstance(value, Mapping):
        return "{" + ", ".join(f"{k}={_brief(v, limit)}" for k, v in list(value.items())[:4]) + "}"
    if isinstance(value, (list, tuple)):
        head = ", ".join(f"{float(v):.4f}" if isinstance(v, (int, float)) else str(v)
                         for v in list(value)[:limit])
        more = f", +{len(value) - limit}" if len(value) > limit else ""
        return f"[{head}{more}]"
    return str(value)
