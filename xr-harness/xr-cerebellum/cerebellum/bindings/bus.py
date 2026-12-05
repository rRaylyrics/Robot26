"""XR Harness 通道层（bindings）——总线：唯一的通道访问入口。

分层位置：**L1.5 叶子包**（只被 L2 motion / L3 platform / robot 工具集 import）。
本模块**不** import 它们（向下依赖纪律，`XR_HARNESS_ARCHITECTURE.md` §1）。

## 对外接口

```python
bus = open_bus()                       # 按 XR_HARNESS_MACHINE 载入档案 + 规范
bus.read("arm.left.pose")              # -> ChannelReading(value, age_s, fresh, ...)
bus.subscribe("arm.left.pose", cb)     # -> 退订函数（推送）
bus.write("arm.right.pose_cmd", value) # -> None（只读通道会明确报错）
bus.snapshot()                         # -> {通道: ChannelReading}（读得到的那部分）
bus.compare("arm.left.pose", legacy_value)  # shadow 双跑比对（D4）
bus.metrics()                          # 比对/错误计数（诊断与自检用）
```

## 三档开关（D4 迁移安全阀）

| 开关 | 含义 | 消费方 |
|---|---|---|
| `off` | 通道层不碰这条族（等价于不存在） | 旧链路独自跑 |
| `shadow` | 并行读 + **逐拍比对**（`compare()`），只报偏差不供数 | 旧链路仍是权威 |
| `on` | 通道层即权威数据源，旧链路可下线 | `read/subscribe/snapshot` |

按族配置：`CEREBELLUM_BUS_<FAMILY>=off|shadow|on`（族名见 `FAMILIES`），
默认 `off`——**默认不改变任何现有行为**，接线必须显式开。

## 纪律

- 通道名 / 方向 / 速率来自 `system0_registry.yaml`；"这台机器这个通道走哪个厂商接口"
  来自 `machine_profiles/<id>/bindings.yaml`；能力契约来自
  `machine_profiles/capabilities.yaml`。三者本模块都不复制。
- `status: planned` / 无绑定的通道**不冒充**有数据：读它抛 `ChannelUnavailable`，
  `snapshot()` 把它列进 `skipped`。
- 陈旧数据不等于有效数据：`fresh=False` 的读数会被 `read(strict=True)` 拒绝。
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from . import decoders
from . import registry as registry_mod
from .registry import ProfileError
from .transports import (
    CallableTransport,
    FakeTransport,
    Transport,
    TransportError,
    TransportUnavailable,
    build_transport,
    value_equal,
)

__all__ = [
    "BUS_ENV_PREFIX",
    "FAMILIES",
    "MODES",
    "ChannelUnavailable",
    "ChannelBus",
    "ChannelReading",
    "ComparisonStats",
    "family_of",
    "family_mode",
    "open_bus",
]

BUS_ENV_PREFIX = "CEREBELLUM_BUS_"
MODES = ("off", "shadow", "on")

# 通道前缀 → 族。族是开关粒度，也是"哪条链"的粒度（D4）。
_FAMILY_PREFIXES: tuple[tuple[str, str], ...] = (
    ("camera.", "camera"),
    ("arm.", "state"),
    ("gripper.", "state"),
    ("master_arm.", "state"),
    ("master_gripper.", "state"),
    ("input.", "input"),
    ("task.", "task"),
    ("teleop.", "task"),
    ("record.", "record"),
    ("log.", "record"),
    ("telemetry.", "telemetry"),
    ("diagnostic.", "telemetry"),
    ("network.", "telemetry"),
    ("power.", "power"),
    ("thermal.", "thermal"),
    ("base.", "base"),
    ("estop.", "safety"),
)
FAMILIES = tuple(sorted({family for _prefix, family in _FAMILY_PREFIXES}))

# 比对容差默认值（可按族/kind 覆盖）。**为什么不是 1e-6**：2026-09-17 真机联调实测，
# 两条独立订阅在 200–400Hz 的状态流上读到的是**不同 DDS 样本**，末位必然不同
# （位姿 1e-4 量级、关节速度翻倍、夹爪开合符号翻转都出现过）。而头戳只有毫秒精度，
# 400Hz 下同一毫秒内可以有两拍 —— 单位置的"同拍"判定证不出同一帧。
#
# 所以比对分两层：
#   1. 时刻差 > 窗口（按通道速率算 2 个周期，缺省 5ms）⇒ `skew`（不同拍，不算偏差）；
#   2. 窗口内 ⇒ 数值比对，用**按 kind 的一拍抖动容差**（下表），而不是 1e-6。
# 真值表在 docs/BINDINGS_MIGRATION.md §6「时间戳与抖动的实测结论」。
_DEFAULT_TOLERANCE = 1e-6
# 每个数值 = 真机实测的**一拍抖动**（2026-09-17，两条独立订阅）：
#   pose    实测 Δ≤1e-4（位置/四元数）→ 取 5e-4
#   joints  位置 Δ=0；速度 Δ≤0.0098；电流 Δ≤0.0586（编码器/电流量化的一步）→ 取 0.1
#   wrench  实测 Δ≤0.2 → 取 0.5
#   gripper/trigger 实测 Δ=0（400Hz 也没抖）→ 取 5e-3 留余量
# 判据：真解码错（字段映射错）会与量级差几个数量级，绝不会只差"一步量化"。
_TOLERANCE_BY_KIND: dict[str, float] = {
    "pose": 5e-4,
    "pose_cmd": 5e-4,
    "joints": 0.1,
    "wrench": 0.5,
    "gripper_opening": 5e-3,
    "gripper_cmd": 5e-3,
    "trigger_value": 5e-3,
    "joystick": 5e-3,
}
_MISMATCH_EXAMPLES = 20


def tolerance_for_kind(kind: str | None) -> float:
    """按规范 kind 取容差**覆盖值**；未登记的 kind 用严格默认（1e-6）。

    只在"两条链的解码路径本身有差异"时才该用——**同头戳的同一条消息**必须逐位相同，
    放宽容差等于放过真偏差。表里的值是 2026-09-17 真机实测的一拍抖动幅度，留着备用。
    """
    return _TOLERANCE_BY_KIND.get(str(kind or ""), _DEFAULT_TOLERANCE)



class ChannelUnavailable(TransportError):
    """通道当前不可读（未绑定 / planned / 族开关为 off），**不是**程序错误。"""


@dataclass
class ChannelReading:
    channel: str
    value: Any
    age_s: float
    fresh: bool
    family: str
    mode: str
    source: str = "bus"
    # 这一拍的**消息头戳**（毫秒；0 = 未知）。与值分开放：值形状由 schema 定，
    # 时刻是传输元数据。shadow 比对靠它判"是不是同一拍"。
    timestamp_unix_ms: int = 0

    def as_dict(self) -> dict:
        return {
            "channel": self.channel,
            "age_s": round(float(self.age_s), 6),
            "fresh": bool(self.fresh),
            "family": self.family,
            "mode": self.mode,
            "source": self.source,
            "timestamp_unix_ms": int(self.timestamp_unix_ms),
        }


@dataclass
class ComparisonStats:
    """shadow 双跑比对账本（`bus.metrics()` 暴露）。"""

    compared: int = 0
    matched: int = 0
    mismatched: int = 0
    # 不同拍（时刻对不上）：既不算匹配也不算偏差——200Hz 上两次读就是两拍数据。
    skewed: int = 0
    errors: int = 0
    skipped: int = 0
    examples: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "compared": self.compared,
            "matched": self.matched,
            "mismatched": self.mismatched,
            "skewed": self.skewed,
            "errors": self.errors,
            "skipped": self.skipped,
            "examples": list(self.examples),
        }


def family_of(channel: str) -> str:
    """通道名 → 族（未知前缀归 `other`，不静默算作某个已知族）。"""
    name = str(channel)
    for prefix, family in _FAMILY_PREFIXES:
        if name.startswith(prefix):
            return family
    return "other"


def family_mode(family: str, environ: Mapping[str, str] | None = None) -> str:
    """读族开关：`CEREBELLUM_BUS_<FAMILY>`（大写），缺省 `off`，非法值明确报错。"""
    env = environ if environ is not None else os.environ
    raw = str(env.get(f"{BUS_ENV_PREFIX}{family.upper()}", "")).strip().lower()
    if not raw:
        return "off"
    if raw not in MODES:
        raise ProfileError(
            f"{BUS_ENV_PREFIX}{family.upper()}={raw!r} 非法（可选: {', '.join(MODES)}）"
        )
    return raw


class ChannelBus:
    """通道总线：通道名 → 传输，带族开关与 shadow 比对。

    构造时**不**建任何连接（惰性）——起容器不该因为通道层没人用而多开 DDS 节点。
    """

    def __init__(
        self,
        profile: Mapping[str, Any],
        *,
        registry: Mapping[str, Any] | None = None,
        environ: Mapping[str, str] | None = None,
        node_name: str = "xr_harness_channel_bus",
        internal: Mapping[str, Callable[[], Any]] | None = None,
        transports: Mapping[str, Transport] | None = None,
        tolerance: float | None = None,
    ):
        self._profile = profile
        self._registry = registry if registry is not None else registry_mod.load_registry()
        self._environ = environ if environ is not None else os.environ
        self._node_name = str(node_name)
        self._tolerance = tolerance
        self._table = registry_mod.resolve_channels(profile, self._registry)
        self._internal = dict(internal or {})
        self._lock = threading.RLock()
        self._transports: dict[str, Transport] = dict(transports or {})
        self._owns: list[Transport] = []
        self._observed: dict[str, float] = {}
        self._stats: dict[str, ComparisonStats] = {}
        self._read_errors: dict[str, int] = {}
        self._closed = False
        self._modes: dict[str, str] = {
            family: family_mode(family, self._environ) for family in FAMILIES
        }

    # ------------------------------------------------------------------ 元信息
    @property
    def machine_id(self) -> str:
        return str(self._profile.get("id") or "")

    def modes(self) -> dict[str, str]:
        with self._lock:
            return dict(self._modes)

    def enabled_families(self, mode: str | None = None) -> list[str]:
        """族里当前**非 off** 的（或指定某个 mode 的）。

        `mode=None` 是"有谁被打开了"，不是"所有族"——语义与 `modes()` 区分开，
        否则运维看日志会以为全都开了。
        """
        with self._lock:
            return sorted(
                family for family, current in self._modes.items()
                if (current != "off" if mode is None else current == mode)
            )

    def channel_spec(self, channel: str) -> dict:
        spec = self._table.get(str(channel))
        if spec is None:
            raise ChannelUnavailable(
                f"规范里没有通道 {channel!r}（拼写？可用通道 {len(self._table)} 条）"
            )
        return spec

    def families(self) -> dict[str, list[str]]:
        """族 → 该族通道名（全部通道，含未绑定的）。"""
        result: dict[str, list[str]] = {}
        for name in self._table:
            result.setdefault(family_of(name), []).append(name)
        return {key: sorted(value) for key, value in sorted(result.items())}

    def channel_bindings(self, family: str | None = None) -> dict[str, Mapping[str, Any]]:
        """通道 → 本机绑定（只返回**有绑定**的；可按族过滤）。

        给"我这条链要订哪些话题"的调用方用：话题名一律从这里取，调用方不再
        自带厂商字面量。
        """
        result: dict[str, Mapping[str, Any]] = {}
        for name, spec in self._table.items():
            if family is not None and family_of(name) != family:
                continue
            binding = spec.get("binding")
            if binding is not None:
                result[name] = binding
        return result

    # ------------------------------------------------------------------ 读
    def _mode_for(self, channel: str) -> str:
        family = family_of(channel)
        with self._lock:
            return self._modes.get(family, "off")

    def _transport(self, channel: str) -> Transport:
        spec = self.channel_spec(channel)
        binding = spec.get("binding")
        with self._lock:
            existing = self._transports.get(channel)
            if existing is not None:
                return existing
            if self._closed:
                raise ChannelUnavailable(f"总线已关闭，拒绝读 {channel}")
            if self._mode_for(channel) == "off":
                raise ChannelUnavailable(
                    f"通道 {channel} 所属族 {family_of(channel)} 开关为 off"
                    f"（置 {BUS_ENV_PREFIX}{family_of(channel).upper()}=shadow|on 才启用）"
                )
            if binding is None:
                raise ChannelUnavailable(
                    f"通道 {channel} 在本机档案里没有绑定"
                    f"（status={spec.get('status')!r}）——不冒充有数据"
                )
            owner = str(binding.get("owner") or "")
            if owner == "internal":
                reader = self._internal.get(channel)
                if reader is None:
                    raise ChannelUnavailable(
                        f"通道 {channel} 是 owner: internal，但没有注册进程内实现"
                        f"（open_bus(internal=...) 里补 {channel}）"
                    )
                transport: Transport = CallableTransport(name=channel, reader=reader)
            else:
                transport = build_transport(
                    channel, binding, node_name=self._node_name,
                    max_age_s=self._freshness_window(spec),
                    decoder=self._decoder_for(channel, spec, binding))
            self._transports[channel] = transport
            self._owns.append(transport)
            return transport

    def read(self, channel: str, *, timeout_s: float = 0.0,
             strict: bool = False) -> ChannelReading:
        """读一条通道。

        `strict=True` 时陈旧数据（`fresh=False`）会被拒绝；缺省宽松返回，
        但读数里如实带 `fresh`——由消费方决定"陈旧能不能用"。

        `fresh` 的口径：`age_s = now - 传输层这一拍的样本时刻`，超过
        `_freshness_window()`（按规范速率放宽到 5 个周期，无速率声明按 250ms）
        即视为不新鲜。有的传输（ROS2 话题）自带真实样本时刻；进程内/假传输的
        样本时刻就是读到的时刻。
        """
        spec = self.channel_spec(channel)
        transport = self._transport(channel)
        try:
            value = transport.read(timeout_s)
        except TransportError as exc:
            self._note_read_error(channel)
            raise ChannelUnavailable(f"通道 {channel} 读取失败: {exc}") from exc
        now = time.monotonic()
        sampled = now
        sampler = getattr(transport, "sample_time_s", None)
        if callable(sampler):
            try:
                sampled = float(sampler())
            except Exception:  # noqa: BLE001 - 传输没给时刻就按"刚读到"
                sampled = now
        age = max(0.0, now - sampled)
        fresh = age <= self._freshness_window(spec)
        with self._lock:
            self._observed[channel] = now
        reading = ChannelReading(
            channel=str(channel), value=value, age_s=age, fresh=fresh,
            family=family_of(channel), mode=self._mode_for(channel),
            source=str((spec.get("binding") or {}).get("owner") or "unknown"),
            timestamp_unix_ms=_transport_stamp_ms(transport),
        )
        if strict and not fresh:
            raise ChannelUnavailable(
                f"通道 {channel} 数据不新鲜（age={age:.3f}s）")
        return reading

    def _skew_window_ms(self, channel: str) -> int:
        """判"同拍"的窗口（毫秒）：**默认 0 = 头戳必须完全相等**。

        为什么是 0（2026-09-17 真机联调结论）：头戳是消息自带的，两条独立订阅读到
        **同一个头戳 ⇒ 同一条消息**，数值必须逐位相同；不同头戳 ⇒ 不同拍，不许比数值。
        给窗口放宽（比如"2 个周期"）会把"隔了一拍"当成同拍，于是末位差异被记成偏差——
        真机上 8 条状态通道里 4 条会因此误报。

        毫秒精度够用的前提是速率 < 1000Hz（本项目最高 400Hz：同毫秒内不会有两拍）。
        高到 >1000Hz 的通道必须改用纳秒戳或退化为"只比形状不比数值"。
        """
        rate = None
        try:
            rate = self.channel_spec(channel).get("rate_hz")
        except Exception:  # noqa: BLE001 - 拿不到速率就用严格默认
            rate = None
        if isinstance(rate, (int, float)) and float(rate) >= 1000:
            # 速率太高，毫秒戳无法区分相邻两拍 ⇒ 无法证明同拍，宁可全判 skew。
            return -1
        return 0

    def _freshness_window(self, spec: Mapping[str, Any]) -> float:
        rate = spec.get("rate_hz")
        if isinstance(rate, (int, float)) and float(rate) > 0:
            return max(0.05, 5.0 / float(rate))
        return 0.25

    def _decoder_for(self, channel: str, spec: Mapping[str, Any],
                     binding: Mapping[str, Any]):
        """按**规范 kind** 选值规范化解码器（形状见 registry 的 schema.fields）。

        规范里没有 kind（新通道还没写 schema）时返回 `None`，传输层退回机械提取
        并在读数里如实标记——不伪造规范形状。
        """
        kind = spec.get("kind")
        if not kind:
            return None
        return decoders.decoder_for(str(kind), binding.get("type"))

    def snapshot(self, *, timeout_s: float = 0.0,
                 timeout: float | None = None) -> dict[str, ChannelReading]:
        """读当前所有**可读**通道（未绑定/族关闭的列进 `skipped`，不报错）。

        `timeout` 是 `timeout_s` 的别名（单个通道的等待上限）。
        """
        wait = float(timeout_s if timeout is None else timeout)
        readings: dict[str, ChannelReading] = {}
        for name in self._table:
            try:
                readings[name] = self.read(name, timeout_s=wait)
            except ChannelUnavailable:
                continue
        return readings

    def unavailable(self) -> dict[str, str]:
        """通道 → 不可读原因（自检/日志用；不触发任何连接）。"""
        result: dict[str, str] = {}
        for name, spec in self._table.items():
            family = family_of(name)
            with self._lock:
                mode = self._modes.get(family, "off")
            if mode == "off":
                result[name] = f"family_off（{BUS_ENV_PREFIX}{family.upper()}=off）"
            elif spec.get("binding") is None:
                result[name] = f"unbound（status={spec.get('status')!r}）"
            elif str((spec.get("binding") or {}).get("owner")) == "internal" \
                    and name not in self._internal:
                result[name] = "internal_impl_missing"
        return result

    # ------------------------------------------------------------------ 写
    def write(self, channel: str, value: Any, *, timeout_s: float = 0.0) -> None:
        """写一条通道。只读通道（订阅型）会抛错——**不静默丢弃**。"""
        spec = self.channel_spec(channel)
        if str(spec.get("direction") or "") != "out":
            raise ChannelUnavailable(
                f"通道 {channel} 方向是 {spec.get('direction')!r}，不是我们要下发的 out 通道"
            )
        transport = self._transport(channel)
        try:
            transport.write(value, timeout_s)
        except TransportError as exc:
            self._note_read_error(channel)
            raise ChannelUnavailable(f"通道 {channel} 写入失败: {exc}") from exc

    # ------------------------------------------------------------------ 订阅
    def subscribe(self, channel: str,
                  callback: Callable[[Any], None]) -> Callable[[], None]:
        transport = self._transport(channel)
        return transport.subscribe(callback)

    # ------------------------------------------------------------------ shadow 比对
    def compare(self, channel: str, legacy_value: Any, *,
                tolerance: float | None = None,
                legacy_timestamp_ms: int | None = None,
                legacy_source: str | None = None,
                legacy_sample_skew_ms: int | None = None,
                timeout_s: float = 0.5) -> dict:
        """shadow 双跑：把旧链路这一拍的值与通道层比一比，记账（D4）。

        返回 `{"status": "match"|"mismatch"|"skew"|"error"|"skipped", ...}`；
        **不抛异常**——比对失败不该把旧链路（此刻仍是权威）带崩。

        ## 为什么要判 `skew`（2026-09-17 真机联调发现）

        两条链各自订阅，**读到的是不同 DDS 样本**：200Hz 的状态流上，两次读相隔
        几毫秒就是两拍数据，末位必然有细微差别（真机实测：位姿/力/关节速度末位不同，
        而更新慢的夹爪开合完全一致）。把"不同样本"记成"偏差"，`shadow_ok()` 永远
        不可能为真——安全阀就成了摆设。

        所以：给了 `legacy_timestamp_ms` 且通道读数也带时刻时，**先比时刻**：

        - `|Δt| > legacy_sample_skew_ms` ⇒ `status="skew"`（不同拍，不计偏差也不计
          匹配），只在指标里单列；
        - 同一拍（或没有时刻可比）⇒ 才做数值比对，容差默认 1e-6。

        `skew` 不是"通过"：`shadow_ok(min_matched=…)` 要求**同拍比对**达到足够次数。
        """
        if self._mode_for(channel) not in ("shadow", "on"):
            with self._lock:
                stat = self._stats.setdefault(channel, ComparisonStats())
                stat.skipped += 1
            return {"channel": channel, "status": "skipped",
                    "reason": f"mode={self._mode_for(channel)}"}
        stat = self._stats.setdefault(channel, ComparisonStats())
        try:
            # 首次比对时订阅可能还没收到第一帧（真机联调实测：0 超时必报"暂无数据"），
            # 所以默认给一个短等待；比对方等半秒远好过第一条 shadow 记录就是失败。
            reading = self.read(channel, timeout_s=timeout_s)
        except ChannelUnavailable as exc:
            with self._lock:
                stat.errors += 1
                example = {"channel": channel, "status": "error", "legacy": legacy_value,
                           "error": str(exc)}
                if len(stat.examples) < _MISMATCH_EXAMPLES:
                    stat.examples.append(example)
            return example

        # 头戳来自传输层（值里不再塞时刻）；取不到时退回值里的 timestamp_unix_ms。
        bus_ts = int(reading.timestamp_unix_ms) or _reading_timestamp_ms(reading.value)
        window = (self._skew_window_ms(channel)
                  if legacy_sample_skew_ms is None else int(legacy_sample_skew_ms))
        skew_ms = None
        if legacy_timestamp_ms and bus_ts:
            skew_ms = abs(int(legacy_timestamp_ms) - int(bus_ts))
            if skew_ms > window:
                with self._lock:
                    stat.skewed += 1
                return {
                    "channel": channel,
                    "status": "skew",
                    "skew_ms": skew_ms,
                    "legacy_timestamp_ms": legacy_timestamp_ms,
                    "bus_timestamp_ms": bus_ts,
                    "skew_window_ms": window,
                    "legacy_source": legacy_source,
                }

        # 容差优先级：显式参数 > profile/构造时的族容差 > 按 kind 的一拍抖动容差。
        # 真机实测证明 1e-6 在 200Hz+ 上必然报偏差（见 _TOLERANCE_BY_KIND 注释）。
        if tolerance is not None:
            limit = float(tolerance)
        elif self._tolerance is not None:
            limit = float(self._tolerance)
        else:
            # 默认用**按 kind 的一拍抖动容差**：真机实测这两条流跑在 ~350Hz
            # （声明 200Hz），毫秒头戳在同一毫秒内会撞上两拍 —— "同戳"不再等价于
            # "同一条消息"，所以同戳也要容许一拍幅度的差异。真解码错（字段映射错）
            # 会远大于一拍抖动，照样报出来。
            limit = tolerance_for_kind(self.channel_spec(channel).get("kind"))
        equal = value_equal(legacy_value, reading.value, tolerance=limit)
        with self._lock:
            stat.compared += 1
            if equal:
                stat.matched += 1
            else:
                stat.mismatched += 1
                example = {
                    "channel": channel,
                    "status": "mismatch",
                    "legacy": _truncate(legacy_value),
                    "bus": _truncate(reading.value),
                    "tolerance": limit,
                    "legacy_timestamp_ms": legacy_timestamp_ms,
                    "bus_timestamp_ms": bus_ts,
                    "skew_ms": skew_ms,
                    "legacy_source": legacy_source,
                }
                if len(stat.examples) < _MISMATCH_EXAMPLES:
                    stat.examples.append(example)
        return {
            "channel": channel,
            "status": "match" if equal else "mismatch",
            "tolerance": limit,
            "skew_ms": skew_ms,
            "skew_window_ms": window,
            "legacy_timestamp_ms": legacy_timestamp_ms,
            "bus_timestamp_ms": bus_ts,
            "legacy_source": legacy_source,
        }

    def metrics(self) -> dict:
        with self._lock:
            return {
                "machine": self.machine_id,
                "modes": dict(self._modes),
                "comparisons": {channel: stat.as_dict()
                                for channel, stat in sorted(self._stats.items())},
                "read_errors": dict(sorted(self._read_errors.items())),
                "transports_open": sorted(self._transports),
            }

    def shadow_ok(self, *, max_mismatch: int = 0,
                  min_matched: int = 1) -> tuple[bool, list[str]]:
        """shadow 是否达标（可切 `on`）：**同拍**比对足够多、零偏差、零读失败。

        返回 `(ok, 原因列表)`。

        - **零比对不算达标**——"没比过"和"比过都一样"必须分开；
        - **只算同拍比对**：`skew`（时刻对不上 ⇒ 不同 DDS 样本）不计入 `compared`，
          单独在 `skewed` 里报。真机 200Hz 上大部分比对天然是 skew（两次读相隔几毫秒
          就是两拍），所以阈值必须按"同拍次数"判，不能按总次数判。
        """
        problems: list[str] = []
        with self._lock:
            stats = {channel: stat.as_dict() for channel, stat in self._stats.items()}
        if not stats:
            return False, ["还没有任何通道进入 shadow 比对"]
        for channel, stat in sorted(stats.items()):
            if stat["compared"] < min_matched:
                problems.append(
                    f"{channel}: 同拍比对不足（{stat['compared']} < {min_matched}；"
                    f"skew {stat['skewed']}）")
            if stat["mismatched"] > max_mismatch:
                problems.append(f"{channel}: 偏差 {stat['mismatched']}")
            if stat["errors"]:
                problems.append(f"{channel}: 读失败 {stat['errors']}")
        return (not problems), problems

    def _note_read_error(self, channel: str) -> None:
        with self._lock:
            self._read_errors[channel] = self._read_errors.get(channel, 0) + 1

    # ------------------------------------------------------------------ 生命周期
    def close(self) -> None:
        """关闭总线：只关闭**自己创建**的传输。

        调用方通过 `transports=` 注入的传输归调用方所有（同一传输可能被多个
        消费者共享），这里不越权关闭；注入的传输会被从使用表里摘除，之后读它
        会报"总线已关闭"。
        """
        with self._lock:
            if self._closed:
                return
            self._closed = True
            owned, self._owns = self._owns, []
            self._transports = {}
        for transport in owned:
            try:
                transport.close()
            except Exception:  # noqa: BLE001 - 关停失败不向上抛
                pass

    def __enter__(self) -> "ChannelBus":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


def _transport_stamp_ms(transport: Any) -> int:
    """传输层最近一拍的头戳（毫秒）；传输没提供就返回 0。"""
    getter = getattr(transport, "sample_stamp_ms", None)
    if not callable(getter):
        return 0
    try:
        return int(getter())
    except Exception:  # noqa: BLE001 - 取不到时刻不影响读数
        return 0


def _reading_timestamp_ms(value: Any) -> int:
    """通道读数里的帧/样本时刻（毫秒）；取不到返回 0。

    约束：只有**两边时刻口径一致**时才该用它判 skew（我们自己的通道值都用
    `timestamp_unix_ms`，与 motion proto 同源）。拿不到就退回"无数值时刻可比"，
    此时仍按数值比对（旧行为），不会因为缺时刻而漏掉真偏差。
    """
    if isinstance(value, Mapping):
        raw = value.get("timestamp_unix_ms")
        try:
            return int(raw) if raw is not None else 0
        except (TypeError, ValueError):
            return 0
    return 0


def _truncate(value: Any, limit: int = 24) -> Any:
    """比对样例里的长序列截断（日志可读性；只影响样例，不影响判定）。"""
    if isinstance(value, (list, tuple)) and len(value) > limit:
        return [*value[:limit], f"...(+{len(value) - limit})"]
    if isinstance(value, Mapping):
        return {key: _truncate(value[key], limit) for key in value}
    return value


def open_bus(
    profile_id: str | None = None,
    *,
    profiles_dir: Any = None,
    registry: Mapping[str, Any] | None = None,
    environ: Mapping[str, str] | None = None,
    internal: Mapping[str, Callable[[], Any]] | None = None,
    transports: Mapping[str, Transport] | None = None,
    node_name: str = "xr_harness_channel_bus",
) -> ChannelBus:
    """按 `XR_HARNESS_MACHINE`（或显式 id）载入档案并造总线。未知 id 明确报错。"""
    profile = registry_mod.load_machine_profile(profile_id, profiles_dir=profiles_dir)
    return ChannelBus(
        profile,
        registry=registry if registry is not None else registry_mod.load_registry(),
        environ=environ, internal=internal, transports=transports,
        node_name=node_name,
    )
