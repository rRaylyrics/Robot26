"""XR Harness 通道层（bindings）——机器档案与厂商绑定的唯一载入点。

分层位置：**L1.5 叶子包**。只允许被 L2（motion）/ L3（platform）/ robot 工具集 import；
本包自己**不** import motion/platform（向下依赖纪律，见 XR_HARNESS_ARCHITECTURE.md §1）。

职责（M1 第一片）：
  - 载入 `machine_profiles/<id>/profile.yaml`（这台机器用哪个适配器、绑定表在哪）；
  - 载入 `machine_profiles/<id>/bindings.yaml`（规范通道 → 厂商接口）；
  - 与 `system0_registry.yaml`（规范：通道/方向/schema/速率/唯一写者）合并成**通道表**，
    并在这里做 schema 校验与「唯一写者」校验；
  - 未知机器 id 必须**明确报错并列出可用 id**，绝不静默回落（历史教训：config 静默回落
    localhost 会让换机指向空气）。

下一步（M1 后半）：`bus.py` 的 read/subscribe/write/snapshot 成为唯一通道访问入口，
各族 `vendor_*.py` 提供绑定实现。台账见 docs/BINDINGS_MIGRATION.md。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Mapping

import yaml

__all__ = [
    "ProfileError",
    "DEFAULT_MACHINE",
    "MACHINE_ENV",
    "BINDING_FORMS",
    "READABLE_FORMS",
    "binding_form",
    "binding_target",
    "describe_binding",
    "require_readable_binding",
    "cerebellum_root",
    "default_profiles_dir",
    "default_registry_path",
    "default_catalog_path",
    "list_machine_profiles",
    "machine_id",
    "load_capability_catalog",
    "load_machine_profile",
    "load_registry",
    "machine_summary",
    "absent_channels",
    "resolve_capabilities",
    "resolve_channels",
]

MACHINE_ENV = "XR_HARNESS_MACHINE"
DEFAULT_MACHINE = "desktop"

# 绑定的**服务形式**（"不论厂商怎么提供，都桥进同一套通道"的落点）。
#   topic          —— ROS2/DDS 话题（订阅或发布）
#   http           —— HTTP（JSON 或二进制；轮询读 / POST 写）
#   service        —— 请求-响应式 RPC（gRPC/其他；动作类通道用）
#   service_family —— 同一前缀下的一组服务 + 可选状态话题（如厂商 RecorderAct：
#                     `/bag_recorder/recorder_act|recorder_upload|…`）。用**一个**
#                     通道声明整个服务族，免得 6 个服务名散落到调用方代码里。
#   tool           —— 厂商命令行工具/可执行（如 robot_log 打包日志）
#   internal       —— 进程内实现（我们自己算出来的值，或 CI/mock）
BINDING_FORMS = ("topic", "http", "service", "service_family", "tool", "internal")
# in（我们读）通道允许的形式：订阅或轮询。裸 `service` / `service_family` 是
# "一次请求一次应答"，撑不起 200Hz 的状态流，因此 in 通道不接受它们
# （要轮询式服务就声明 `url`）。
READABLE_FORMS = ("topic", "http", "internal")

# 能力契约的四个分区（参照 W3C WoT 的 Interaction Affordances）与它们要求的通道方向。
_CAPABILITY_SECTIONS = (
    ("provides", "in"),   # 厂商 → XR Harness（我们读）
    ("requires", "out"),  # XR Harness → 厂商（我们写）
    ("actions", None),    # 请求/响应式交互（RPC/服务）
    ("events", None),     # 边沿事件
)

_CEREBELLUM_ROOT = Path(__file__).resolve().parent.parent


class ProfileError(ValueError):
    """机器档案/绑定表的载入或校验失败（消息要能直接给现场看）。"""


def cerebellum_root() -> Path:
    """cerebellum 仓库根（`system0_registry.yaml` / `machine_profiles/` 所在处）。"""
    return _CEREBELLUM_ROOT


def default_profiles_dir() -> Path:
    return _CEREBELLUM_ROOT / "machine_profiles"


def default_registry_path() -> Path:
    return _CEREBELLUM_ROOT / "system0_registry.yaml"


def default_catalog_path() -> Path:
    return default_profiles_dir() / "capabilities.yaml"


def binding_form(binding: Mapping[str, Any] | None) -> str | None:
    """一条绑定声明的**服务形式**；无法识别返回 `None`（由调用方报错，不猜）。

    判据只看"填了哪个字段"，不看字段值长什么样：
      `owner: internal` → internal；`url:` → http；`topic:` → topic；
      `services:` / `service_prefix:` → service_family；`service:` → service；
      `tool:` → tool（厂商命令行工具）。
    优先级按"最具体到最泛"：internal > url > topic > service_family > service > tool。
    """
    if not isinstance(binding, Mapping):
        return None
    if str(binding.get("owner") or "").strip() == "internal":
        return "internal"
    if str(binding.get("url") or "").strip():
        return "http"
    if str(binding.get("topic") or "").strip():
        return "topic"
    if binding.get("services") or str(binding.get("service_prefix") or "").strip():
        return "service_family"
    if str(binding.get("service") or "").strip():
        return "service"
    if str(binding.get("tool") or "").strip():
        return "tool"
    return None


def binding_target(binding: Mapping[str, Any] | None) -> str:
    """绑定的地址/名字（日志与通道表用）；无法识别返回空串。"""
    if not isinstance(binding, Mapping):
        return ""
    form = binding_form(binding)
    if form == "internal":
        return str(binding.get("adapter") or "(内部实现)")
    if form == "http":
        return str(binding.get("url") or "")
    if form == "topic":
        return str(binding.get("topic") or "")
    if form == "service":
        return str(binding.get("service") or "")
    if form == "service_family":
        prefix = str(binding.get("service_prefix") or "").strip()
        names = binding.get("services") or {}
        if prefix and isinstance(names, Mapping) and names:
            return prefix
        return prefix or "(服务族)"
    if form == "tool":
        return str(binding.get("tool") or "")
    return ""


def describe_binding(binding: Mapping[str, Any] | None) -> str:
    """`形式:地址` 的可读形式（通道表/自检/错误信息统一口径）。"""
    form = binding_form(binding)
    if form is None:
        return "（无绑定）"
    return f"{form}:{binding_target(binding) or '?'}"


def require_readable_binding(channel: str, binding: Mapping[str, Any] | None) -> None:
    """in（我们读）通道的绑定形态门（状态族/相机族共用）。

    允许 topic / http / internal；`service:`（一次请求一次应答）撑不起高频流，
    明确拒绝并给出替代写法——**不静默接受**。
    """
    form = binding_form(binding)
    if form is None:
        raise ProfileError(
            f"通道 {channel} 的绑定没有可识别的服务形式：需要 "
            f"topic / url / service / tool / owner: internal 之一"
            f"（收到 {sorted(binding or {})}）")
    if form not in READABLE_FORMS:
        raise ProfileError(
            f"通道 {channel} 是 in（我们读）通道，不接受 {form} 形式的绑定——"
            f"一次请求一次应答撑不起这个速率。请用 topic（订阅）或 url（轮询），"
            f"或改声明 owner: internal")


def absent_channels(profile: Mapping[str, Any],
                    registry: Mapping[str, Any] | None = None) -> dict[str, str]:
    """这台机器**如实声明"没有"的通道** → `{通道: 原因}`。

    三态声明：有绑定（接上了）/ `planned`（以后会有）/ `absent`（这台机器确实没有）。
    第三态是真机审计的产物（2026-09-17）：厂商 build 不发某条话题时，与其让消费者订
    一条死话题、让审计报一堆假 MISSING，不如把"没有"写进档案——差集本身成了可审的配置。

    校验：absent 的通道必须在规范里登记，且**不能同时有绑定**（那是自相矛盾）。
    """
    raw = profile.get("absent_channels") or {}
    if not isinstance(raw, Mapping):
        raise ProfileError("profile.yaml 的 absent_channels 必须是映射（通道 → 原因）")
    if not raw:
        return {}
    spec_channels = (registry if registry is not None
                     else load_registry()).get("channels") or {}
    bindings = profile.get("bindings_channels") or {}
    result: dict[str, str] = {}
    for name, reason in raw.items():
        channel = str(name)
        if channel not in spec_channels:
            raise ProfileError(f"absent_channels 里的 {channel!r} 不在规范里（拼写？）")
        if channel in bindings:
            raise ProfileError(f"通道 {channel} 既声明 absent 又有绑定——二选一")
        result[channel] = str(reason or "本机没有该通道")
    return result


def as_profile(profile_or_id: Any = None) -> dict:
    """把"档案 id / 已载入的档案映射 / None"统一成**档案映射**。

    为什么要有这个：各 `vendor_*.py` 解析器的参数一度写成 `profile_id`，调用方却习惯
    传档案映射 ⇒ `load_machine_profile(映射)` 抛错 ⇒ 解析器**静默退回内置兜底表**。
    真机审计时才看出来：输入/任务/录制/遥测四族的"实测结果"其实来自兜底表，而兜底表
    恰好等于当前部署机的值，于是看起来完全正常（2026-09-17）。

    统一入口之后，传 id、传映射、传 None 三种用法都走同一条路。
    """
    if profile_or_id is None:
        return load_machine_profile()
    if isinstance(profile_or_id, Mapping):
        return dict(profile_or_id)
    return load_machine_profile(str(profile_or_id))


def _read_yaml(path: Path) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = yaml.safe_load(handle)
    except FileNotFoundError as exc:
        raise ProfileError(f"文件不存在: {path}") from exc
    except yaml.YAMLError as exc:
        raise ProfileError(f"YAML 解析失败: {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ProfileError(f"顶层必须是映射: {path}")
    return data


def list_machine_profiles(profiles_dir: Path | str | None = None) -> list[str]:
    """列出可用机器档案 id（含 profile.yaml 的目录名，按 id 排序）。"""
    root = Path(profiles_dir) if profiles_dir is not None else default_profiles_dir()
    if not root.is_dir():
        return []
    return sorted(
        child.name for child in root.iterdir()
        if child.is_dir() and (child / "profile.yaml").is_file()
    )


def machine_id(profile_id: str | None = None) -> str:
    """解析要用的机器 id：显式参数 > 环境变量 XR_HARNESS_MACHINE > desktop。"""
    if profile_id:
        return str(profile_id).strip()
    raw = str(os.environ.get(MACHINE_ENV, "")).strip()
    return raw or DEFAULT_MACHINE


def load_registry(path: Path | str | None = None) -> dict:
    """载入规范（system0_registry.yaml）。缺 channels 即报错。"""
    resolved = Path(path) if path is not None else default_registry_path()
    registry = _read_yaml(resolved)
    if not isinstance(registry.get("channels"), dict) or not registry["channels"]:
        raise ProfileError(f"规范缺少 channels 段: {resolved}")
    return registry


def load_machine_profile(
    profile_id: str | None = None,
    *,
    profiles_dir: Path | str | None = None,
) -> dict:
    """载入机器档案（profile.yaml + bindings.yaml），并做基本一致性校验。

    返回 {"id","label","system0_profile","actuator","vendor_stack","bindings","channels"}，
    其中 channels 只在 resolve_channels() 里与规范合并。
    """
    root = Path(profiles_dir) if profiles_dir is not None else default_profiles_dir()
    resolved_id = machine_id(profile_id)
    available = list_machine_profiles(root)
    if resolved_id not in available:
        raise ProfileError(
            f"未识别的机器档案 '{resolved_id}'（{MACHINE_ENV}={resolved_id}）——"
            f"可用: {', '.join(available) or '（无）'}；目录: {root}"
        )
    directory = root / resolved_id
    profile = _read_yaml(directory / "profile.yaml")

    for key in ("schema_version", "id", "system0_profile", "actuator", "bindings",
                "capabilities"):
        if key not in profile:
            raise ProfileError(f"profile.yaml 缺字段 {key}: {directory / 'profile.yaml'}")
    if str(profile["id"]) != resolved_id:
        raise ProfileError(
            f"profile.yaml 的 id={profile['id']!r} 与目录名 {resolved_id!r} 不一致: {directory}"
        )
    actuator = profile["actuator"]
    if not isinstance(actuator, Mapping) or not str(actuator.get("adapter") or "").strip():
        raise ProfileError(f"profile.yaml 的 actuator.adapter 必须非空: {directory}")

    bindings_path = directory / str(profile["bindings"])
    bindings = _read_yaml(bindings_path)
    if str(bindings.get("machine") or resolved_id) != resolved_id:
        raise ProfileError(
            f"bindings.yaml 的 machine={bindings.get('machine')!r} 与 {resolved_id!r} 不一致: "
            f"{bindings_path}"
        )
    channels = bindings.get("channels")
    if not isinstance(channels, dict):
        raise ProfileError(f"bindings.yaml 缺少 channels 段: {bindings_path}")
    planned = bindings.get("planned") or []
    if not isinstance(planned, list):
        raise ProfileError(f"bindings.yaml 的 planned 必须是列表: {bindings_path}")

    merged = dict(profile)
    merged["bindings_path"] = str(bindings_path)
    merged["bindings_channels"] = dict(channels)
    merged["planned"] = [str(name) for name in planned]
    return merged


def resolve_channels(
    profile: Mapping[str, Any],
    registry: Mapping[str, Any] | None = None,
) -> dict[str, dict]:
    """把「规范」与「机器绑定」合并成通道表，并校验纪律。

    每条通道返回：
      direction / kind / rate_hz / writer / consumers / status / binding / source

    校验（失败抛 ProfileError）：
      1. bindings.yaml 里的通道名必须在规范里存在（拼写门）；
      2. out 方向必须声明唯一 writer（唯一写者纪律）。

    注意：**"通道有没有绑定"不在这一层判**——那由 `resolve_capabilities()` 按
    「声明的能力」逐能力判（一台机器不必列举自己没有的通道）。这里只如实返回
    `binding` 与 `source`（machine_profile / registry_inline / none）。
    """
    registry = registry if registry is not None else load_registry()
    spec_channels = registry.get("channels") or {}
    machine_bindings = dict(profile.get("bindings_channels") or {})
    planned = set(profile.get("planned") or [])
    # 第三态：本机**如实声明没有**的通道（真机审计产物）。absent 压过一切绑定，
    # 包括规范内联 binding 的迁移期回退——否则"声明没有"会被回退悄悄推翻。
    absent = dict(profile.get("absent_channels") or {})
    # 是否允许回退到规范内联 binding（迁移期专用；默认 False，见 profile 注释）
    inherit_registry_bindings = bool(
        profile.get("inherit_registry_bindings", False))

    unknown = sorted(name for name in machine_bindings if name not in spec_channels)
    if unknown:
        raise ProfileError(
            "bindings.yaml 引用了规范里不存在的通道（拼写或规范未登记）: "
            + ", ".join(unknown)
        )

    # 服务形式门（M2 2026-09-17）：每条绑定必须声明**可识别**的形式。
    # 防的是 `topc:` / `ur:` 这类拼错——它会让这条通道静默变成"没有绑定"，
    # 而档案看起来是写了的。
    malformed = sorted(
        name for name, binding in machine_bindings.items()
        if binding_form(binding) is None
    )
    if malformed:
        details = ", ".join(
            f"{name}（收到 {sorted(machine_bindings[name] or {})}）"
            for name in malformed)
        raise ProfileError(
            "以下通道的绑定没有可识别的服务形式（需要 topic / url / service / "
            f"owner: internal 之一）: {details}"
        )

    table: dict[str, dict] = {}
    unwritten: list[str] = []
    for name, spec in spec_channels.items():
        if not isinstance(spec, dict):
            continue
        binding = machine_bindings.get(name)
        source = "machine_profile"
        if binding is None and inherit_registry_bindings and name not in absent:
            # 迁移期回退：规范里仍有内联 binding（BINDINGS_MIGRATION.md D2）。
            # 只对显式声明 `inherit_registry_bindings: true` 的档案生效（当前仅 desktop）——
            # 否则新机器会"继承"它根本没有的厂商绑定，声明能力就失去意义了。
            binding = spec.get("binding")
            source = "registry_inline" if binding else "none"
        explicit_planned = (
            str(spec.get("status") or "").strip() == "planned" or name in planned
        )
        if name in absent:
            binding = None
            source = "absent"
            status = "absent"
        elif binding is not None:
            status = "declared"
        elif explicit_planned:
            status = "planned"
        else:
            status = str(spec.get("status") or "unbound")
        if spec.get("direction") == "out" and not str(spec.get("writer") or "").strip():
            unwritten.append(name)
        table[name] = {
            "direction": spec.get("direction"),
            "kind": spec.get("kind"),
            "rate_hz": spec.get("rate_hz"),
            "writer": spec.get("writer"),
            "consumers": list(spec.get("consumers") or []),
            "status": status,
            "binding": binding,
            "source": source,
        }

    if unwritten:
        raise ProfileError(
            "以下 out 通道缺 writer（唯一写者纪律）: " + ", ".join(sorted(unwritten))
        )
    return table


def capability_channels(body: Mapping[str, Any]) -> list[str]:
    """能力引用的全部通道（provides/requires/actions/events 的并集，保持声明顺序）。

    结构参照 W3C WoT 的 Interaction Affordances：
      provides = 厂商→XR Harness（我们读，规范 direction: in）
      requires = XR Harness→厂商（我们写，direction: out）
      actions  = 请求/响应式交互（RPC/服务，方向不限）
      events   = 边沿事件（方向不限）
    """
    out: list[str] = []
    for section, _direction in _CAPABILITY_SECTIONS:
        for entry in body.get(section) or []:
            if isinstance(entry, Mapping):
                name = str(entry.get("channel") or "").strip()
                if name:
                    out.append(name)
    return out


def load_capability_catalog(
    path: Path | str | None = None,
    registry: Mapping[str, Any] | None = None,
) -> dict:
    """载入并校验**能力规范**（machine_profiles/capabilities.yaml，schema_version 2）。

    校验（失败抛 ProfileError）：
      1. 结构：name/version/summary/description/status 必填，name == 键名；
      2. 契约条目：每个 provides/requires/actions/events 条目必须带 channel + type；
      3. 通道必须在规范里登记（否则"声明能力"会绕过规范，变成第二事实源）；
      4. 类型一致：条目 type 必须等于规范 kind（wire 类型见 bindings.yaml 的 binding.type）；
      5. 方向一致：provides → direction: in；requires → direction: out；
      6. 速率不许超硬：条目 rate_hz（能力要求的最低速率）必须 ≤ 规范通道速率；
      7. 同能力内不得重复引用同一通道。
    """
    resolved = Path(path) if path is not None else default_catalog_path()
    catalog = _read_yaml(resolved)
    capabilities = catalog.get("capabilities")
    if not isinstance(capabilities, dict) or not capabilities:
        raise ProfileError(f"能力规范缺少 capabilities 段: {resolved}")
    spec_channels = (registry if registry is not None else load_registry()).get(
        "channels") or {}

    for cap_id, body in capabilities.items():
        if not isinstance(body, dict):
            raise ProfileError(f"能力 {cap_id} 必须是映射: {resolved}")
        for key in ("name", "version", "summary", "description", "status"):
            if key not in body:
                raise ProfileError(f"能力 {cap_id} 缺字段 {key}（契约必须自述）: {resolved}")
        if str(body["name"]) != cap_id:
            raise ProfileError(
                f"能力 {cap_id} 的 name={body['name']!r} 与键名不一致: {resolved}")
        status = str(body.get("status") or "available")
        if status not in ("available", "planned"):
            raise ProfileError(
                f"能力 {cap_id} 的 status 必须是 available/planned，收到 {status!r}")

        for section, expected_direction in _CAPABILITY_SECTIONS:
            entries = body.get(section)
            if entries is None:
                continue
            if not isinstance(entries, list):
                raise ProfileError(f"能力 {cap_id} 的 {section} 必须是列表: {resolved}")
            for entry in entries:
                if not isinstance(entry, Mapping) or not str(
                        entry.get("channel") or "").strip():
                    raise ProfileError(
                        f"能力 {cap_id} 的 {section} 条目必须含 channel: {resolved}")
                name = str(entry["channel"])
                spec = spec_channels.get(name)
                if spec is None:
                    raise ProfileError(
                        f"能力 {cap_id} 的 {section} 引用了规范里不存在的通道: {name}")
                declared_type = entry.get("type")
                if not str(declared_type or "").strip():
                    raise ProfileError(
                        f"能力 {cap_id} 的 {name} 缺 type（桥接契约必须声明类型）")
                kind = spec.get("kind")
                if kind and str(declared_type) != str(kind):
                    raise ProfileError(
                        f"能力 {cap_id} 的 {name} 声明 type={declared_type!r} 与规范 "
                        f"kind={kind!r} 不一致")
                if expected_direction and spec.get("direction") and \
                        str(spec["direction"]) != expected_direction:
                    raise ProfileError(
                        f"能力 {cap_id} 的 {section} 通道 {name} 方向不符：规范 "
                        f"direction={spec['direction']!r}，{section} 要求 "
                        f"{expected_direction!r}（provides=厂商→我们，requires=我们→厂商）")
                rate = entry.get("rate_hz")
                channel_rate = spec.get("rate_hz")
                if isinstance(rate, (int, float)) and isinstance(channel_rate, (int, float)) \
                        and float(rate) > float(channel_rate):
                    raise ProfileError(
                        f"能力 {cap_id} 的 {name} 要求 rate_hz={rate} 高于规范通道速率 "
                        f"{channel_rate}（能力只能要求不高于硬件能给的速率）")

        channels = capability_channels(body)
        if not channels:
            raise ProfileError(f"能力 {cap_id} 未引用任何通道: {resolved}")
        duplicates = sorted({name for name in channels if channels.count(name) > 1})
        if duplicates:
            raise ProfileError(
                f"能力 {cap_id} 重复引用通道: " + ", ".join(duplicates))
    return catalog


def resolve_capabilities(
    profile: Mapping[str, Any],
    registry: Mapping[str, Any] | None = None,
    catalog: Mapping[str, Any] | None = None,
) -> dict[str, dict]:
    """把机器声明的能力解析成 `{能力 id: {...}}`（未声明的不出现）。

    这是"新机器先声明能力、再接能力"的**唯一入口**。三道门：
      1. 声明的能力必须在菜单里（拼写门）；
      2. 菜单里 `status: planned` 的能力不许声明（避免"声明了却没实现"）；
      3. 声明的能力，其每个通道都必须已绑定；只有在该通道被列入 bindings.yaml 的
         `planned` 时允许缺（记 degraded，自检里可见，不算错）。
    """
    registry = registry if registry is not None else load_registry()
    catalog = catalog if catalog is not None else load_capability_catalog(registry=registry)
    declared = profile.get("capabilities")
    if not isinstance(declared, Mapping) or not declared:
        raise ProfileError(
            "profile.yaml 必须声明 capabilities（至少一项能力；这是接新机器的第一步）"
        )
    menu = catalog.get("capabilities") or {}
    table = resolve_channels(profile, registry)
    machine_bindings = dict(profile.get("bindings_channels") or {})
    planned = set(profile.get("planned") or [])

    result: dict[str, dict] = {}
    for cap_id, state in declared.items():
        if str(state) != "declared":
            raise ProfileError(
                f"能力 {cap_id} 的声明值必须是 declared，收到 {state!r}"
                "（不要的能力直接不写；规范占位的能力见菜单 status: planned）"
            )
        body = menu.get(cap_id)
        if body is None:
            raise ProfileError(
                f"profile 声明了菜单里没有的能力 {cap_id!r}——菜单可用: "
                + ", ".join(sorted(menu))
            )
        if str(body.get("status") or "available") != "available":
            raise ProfileError(
                f"能力 {cap_id} 在菜单里是 planned（规范已占位、实现未到），不能声明为可用"
            )
        channels: dict[str, dict] = {}
        degraded: list[str] = []
        for name in capability_channels(body):
            spec = table.get(str(name)) or {}
            bound = spec.get("binding") is not None
            channel_planned = str(name) in planned and str(name) not in machine_bindings
            channels[str(name)] = {
                "bound": bool(bound),
                "planned": bool(channel_planned),
                "status": spec.get("status"),
            }
            if not bound:
                if channel_planned:
                    degraded.append(str(name))
                else:
                    raise ProfileError(
                        f"能力 {cap_id} 的通道 {name} 没有绑定——接新机型时要么填绑定，"
                        "要么把该通道写进 bindings.yaml 的 planned"
                    )
        result[cap_id] = {
            "id": cap_id,
            "label": str(body.get("label") or cap_id),
            "probe": body.get("probe"),
            "channels": channels,
            "degraded_channels": degraded,
        }
    return result


def machine_summary(
    profile: Mapping[str, Any],
    registry: Mapping[str, Any] | None = None,
    catalog: Mapping[str, Any] | None = None,
) -> dict:
    """给日志/API 用的机器摘要：声明了哪些能力、通道绑定了几条。"""
    registry = registry if registry is not None else load_registry()
    table = resolve_channels(profile, registry)
    capabilities = resolve_capabilities(profile, registry, catalog)
    return {
        "id": profile.get("id"),
        "label": profile.get("label"),
        "system0_profile": profile.get("system0_profile"),
        "bindings_path": profile.get("bindings_path"),
        "capabilities": [capabilities[key] for key in sorted(capabilities)],
        "channels_total": len(table),
        "channels_bound": sum(1 for spec in table.values() if spec["binding"] is not None),
        "channels_planned": sum(1 for spec in table.values()
                                if spec["status"] == "planned"),
    }
