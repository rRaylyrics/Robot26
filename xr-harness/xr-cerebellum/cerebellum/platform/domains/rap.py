#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""RAP 注册机与能力转发域（2026-10，MCP 三块之三）。

为什么要有这一域：平台自 2026-10 起全面 RAP 化，System 0 执行层的真实能力
清单就写在 `rap.v2.State/Describe` 里（profile / kind / JSON Schema /
semantics / verification）。此前这份清单只被 `rap_discovery` 用来自检
VLA 与设备契约是否匹配，Agent 完全看不到它能调哪些原子能力——页面上的
「RAP 能力」只是静态展示。

本域把 **已经注册在 System0 注册表里的 RAP runtime** 变成平台的一等资源：

* `profiles`   激活 runtime + 逐能力目录（含派生 MCP 工具名、是否暴露）；
* `describe`   原样 Describe（RAP 纪律：能力定义必须保真，不裁剪不猜）；
* `status`     GetStatus（healthy/busy/逐能力 availability）；
* `state`/`obs` State.Read（只读，永不取 run 租约）;
* `call`       通用能力调用，一步一个同步 target 批次；**默认预览**
                （dry_run），只有 `confirm=true` 才真的发 ExecuteAction；
* `register / unregister / refresh / dynamic_tools` 注册机三件套：把哪些
  能力投递给 Agent、投递多少（硬上限）、什么时候重新 Describe。

设计纪律（与 `platform.domains.ops`、`platform.domains.control_plane` 同款）：

* 模块层不 import server（会成环），一律经 `_srv()` 延迟取连接注册表；
* 不新增能力事实：一切以 `State.Describe` 为准，缓存只是 Describe 的快照，
  `refresh` 是唯一刷新入口（掉线/改能力后由调用方或 TTL 触发）；
* 能力调用与平台 run 共用同一道闸：`_control_guarded(("run",), ...)`，
  所以「有人在跑任务」时外部 RAP 动作同样 409，不会和运动环抢机械臂；
* 失败绝不折叠成成功：RAP 流的 truncated / running / failed 一律如实上报，
  并附 request_id 供调用方对账。

依赖纪律：stdlib + grpc/protobuf（平台镜像的机器人包只在完整部署中存在，
因此所有 `cerebellum_robot` 导入都在函数内延迟进行，缺失时给可读错误）。
"""
from __future__ import annotations

from collections import defaultdict
import hashlib
import os
import re
import threading
import time
import uuid
from typing import Any

import data_sources.json_store as json_store
from data_sources.data_root import data_path

__all__ = [
    "RAP_READ_OPERATIONS",
    "RAP_WRITE_OPERATIONS",
    "RAP_OPERATIONS",
    "is_rap_domain",
    "canonical_rap_operation",
    "control_rap_operation",
    "rap_catalog_payload",
    "rap_profiles_payload",
    "rap_dynamic_tools",
    "rap_registry_payload",
    "rap_refresh_registry",
    "rap_snapshot_payload",
    "RAP_ACTION_TEMPLATES",
    "RAP_TOOL_LIMIT",
]

#: 投递给 Agent 的动态工具硬上限。桌面设备全量 action 能力约 5 项（跟随
#: 轨迹、设夹爪、回零、夹爪零点、示教），8 给非桌面机型留了余量；再多就该
#: 让 Agent 用 `rap(op="call")` 的通用通道，而不是把 tools/list 撑爆。
RAP_TOOL_LIMIT = 8

#: `profiles` 目录缓存 TTL。Describe 是只读握手，但每次 tools/list 都打一次
#: 远端会拖慢 MCP 冷启动；30s 足够「改了注册表 → Agent 看见」的体感。
CATALOG_TTL_S = float(os.environ.get("CEREBELLUM_RAP_CATALOG_TTL_S", "30") or 30)

#: 注册机文档（哪些能力投递、上限、刷新节奏）。跑在持久卷上，与
#: system0.json / vla_backends.json 同款「data_root 相对路径」纪律。
RAP_REGISTRY_PATH = data_path("rap_capabilities.json")

RAP_READ_OPERATIONS = ("profiles", "describe", "status", "state", "obs", "action_status")
RAP_WRITE_OPERATIONS = (
    "call",
    "register",
    "unregister",
    "refresh",
    "dynamic_tools",
    "action",
)
RAP_OPERATIONS = tuple(sorted(set(RAP_READ_OPERATIONS) | set(RAP_WRITE_OPERATIONS)))

_DOMAIN_ALIASES = {
    "rap": "rap",
    "rap-capability": "rap",
    "rap_capability": "rap",
    "rap-capabilities": "rap",
    "capability": "rap",
    "capabilities": "rap",
}

_PROFILE_RE = re.compile(r"^rap://[a-z0-9][a-z0-9._/-]*/v[0-9]+$")
_TOOL_NAME_RE = re.compile(r"^rap_[a-z0-9_]{1,48}$")

#: `profiles` 的进程内缓存（每次 Describe 的代价是一次 gRPC 往返）。
_CATALOG: dict[str, Any] = {"at": 0.0, "value": None, "key": ""}


def _srv():
    """The server module itself (lazy: the host imports this module).

    ``import server`` is the identity of `client.runtime` in production (the
    compatibility entry rebinds `sys.modules["server"]`), and importing it here
    is safe because the host always imports `domains.rap` *after* the runtime
    module is loaded. Tests that exercise this domain in isolation therefore do
    not need a stub as long as they install one attribute; `_optional_srv()`
    covers the few read paths that must survive without a running platform.
    """
    import server

    return server


def _optional_srv():
    """`server` when the platform is loaded, else None (pure read helpers)."""
    import sys

    return sys.modules.get("server")


def _system0_registry():
    """The System0 connection registry, or an empty stand-in for isolated use."""
    server = _optional_srv()
    return getattr(server, "SYSTEM0_REGISTRY", None)


def is_rap_domain(domain) -> bool:
    return _DOMAIN_ALIASES.get(str(domain or "").strip().lower()) == "rap"


# --------------------------------------------------------------- registry ---

def _registry_document():
    """Read the delivery registry, returning a normalized document."""
    raw = json_store.read_dict(RAP_REGISTRY_PATH) or {}
    return _normalize_registry(raw)


def _normalize_registry(raw) -> dict:
    """Whitelist the small, Agent-editable delivery policy.

    Everything here is about *what the platform hands to Agents*, never about
    what the robot can do — capabilities stay owned by `Describe`.
    """
    doc = raw if isinstance(raw, dict) else {}
    # 2026-10-27：默认**不投递**动态 RAP 工具。语义动作（回零/夹爪/暂停/取消/
    # 录像…）统一走 motion_action，能力逃生通道走 rap(op="call")，两者都已在
    # 核心工具里；再挂 5~8 个 rap_<capability> 只会让 Agent 在「同一个动作两条
    # 路」之间犹豫（评审 §1.2）。需要时显式打开：
    #   platform_control(domain="rap", operation="registry", payload={"enabled": true})
    enabled = doc.get("enabled", False)
    limit = doc.get("dynamic_tool_limit", RAP_TOOL_LIMIT)
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = RAP_TOOL_LIMIT
    limit = max(0, min(limit, 32))
    allow = doc.get("allow_profiles")
    allow = [str(item) for item in allow] if isinstance(allow, list) else []
    deny = doc.get("deny_capabilities")
    deny = [str(item) for item in deny] if isinstance(deny, list) else []
    runtimes = doc.get("runtimes")
    runtimes = (
        {str(key): bool(value) for key, value in runtimes.items()}
        if isinstance(runtimes, dict) else {}
    )
    return {
        "schema_version": 1,
        "enabled": bool(enabled),
        "dynamic_tool_limit": limit,
        "allow_profiles": allow,
        "deny_capabilities": deny,
        "runtimes": runtimes,
        "updated_at_unix_ms": doc.get("updated_at_unix_ms"),
    }


def rap_registry_payload() -> dict:
    """The delivery policy as the Agent sees it (documents the default).

    默认 ``enabled=False``（不投递动态工具）：语义动作走 ``motion_action``，
    其余能力走 ``rap(op="call")``；``enabled=True`` 时才把能力派生为
    ``rap_<capability>`` 工具（有 ``dynamic_tool_limit``，默认 8）。"""
    document = _registry_document()
    return {
        "ok": True,
        "path": RAP_REGISTRY_PATH,
        "registry": document,
        "defaults": {
            "enabled": False,
            "dynamic_tool_limit": RAP_TOOL_LIMIT,
            "allow_profiles": "空 = 不按 profile 过滤",
            "deny_capabilities": "空 = 不屏蔽任何能力",
            "runtimes": "空 = 全部已注册 runtime 都投递",
        },
        "write_path": "platform_write(changes=[{\"path\": \"rap.dynamic_tools\", \"value\": {...}}])",
    }


def _save_registry(document: dict) -> dict:
    json_store.write_json(RAP_REGISTRY_PATH, document, fsync=True)
    _CATALOG.update(at=0.0, value=None, key="")
    return document


# ------------------------------------------------------------- connections ---

def _connections():
    """Active RAP runtimes from the System0 connection registry.

    Only connections that actually declare RAP (`rpc_service` starts with
    `rap.`) are exposed; the legacy desktop-adapter connection is not a RAP
    runtime and must not appear in the catalog.
    """
    server = _optional_srv()
    registry = _system0_registry()
    connections = getattr(registry, "connections", {}) or {}
    errors = getattr(registry, "errors", {}) or {}
    selected = ""
    try:
        from system0_devices import execution_id
        selected = execution_id(getattr(server, '_system0', {}), server._system0_selected_id()) if server is not None else ""
    except Exception:  # diagnostics must never break a read
        selected = ""
    out = []
    for key, connection in connections.items():
        entry = dict(connection)
        entry.setdefault("id", key)
        out.append({
            "id": entry.get("id"),
            "label": entry.get("label") or entry.get("id"),
            "motion_addr": entry.get("motion_addr"),
            "media_stream_base": entry.get("media_stream_base") or "",
            "selected": entry.get("id") == selected,
            "discovery_error": errors.get(entry.get("id")) or "",
            "raw": entry,
        })
    out.sort(key=lambda item: (not item["selected"], str(item["id"])))
    return out


def _channel(connection, timeout: float = 3.0):
    """Open a short-lived gRPC channel for one RAP call."""
    import grpc

    address = str((connection or {}).get("motion_addr") or "").strip()
    if not address:
        raise ValueError("该 RAP runtime 没有配置 motion_addr")
    channel = grpc.insecure_channel(
        address,
        options=(
            ("grpc.keepalive_time_ms", 20000),
            ("grpc.keepalive_timeout_ms", 5000),
            ("grpc.max_receive_message_length", 32 * 1024 * 1024),
        ),
    )
    return channel


def _transport(connection, timeout: float = 3.0):
    """RapTransport bound to one connection (robot package imported lazily)."""
    try:
        from cerebellum_robot.rap_transport import RapTransport
    except ImportError as exc:  # pragma: no cover - deployment dependent
        raise _RapError(
            "机器人包 cerebellum_robot 不可用：RAP 能力目录需要 rap_transport",
            status=503,
            code="robot_package_unavailable",
        ) from exc
    channel = _channel(connection, timeout)
    return channel, RapTransport(channel, address=connection["motion_addr"])


class _RapError(ValueError):
    """A RAP/target error with an HTTP-friendly status and machine code."""

    def __init__(self, message: str, *, status: int = 400, code: str = "rap_error"):
        super().__init__(message)
        self.status = int(status)
        self.code = str(code)


def _describe_once(connection, timeout: float = 5.0):
    """One `State.Describe`, returning (description, public dict, error text)."""
    from google.protobuf.json_format import MessageToDict

    channel = None
    try:
        from cerebellum_robot import platform_observations as pool
        if pool.configured():
            from cerebellum_robot.rap_protocol import rap_pb2 as pb
            reader=pool.Reader(connection['motion_addr'],None)
            description=reader.Describe(pb.DescribeRequest(),timeout=timeout)
            native=reader.RawDescription()
            return description,MessageToDict(native if native is not None else description,
                preserving_proto_field_name=True),''
        channel, transport = _transport(connection, timeout)
        description = transport.describe(timeout)
        public = MessageToDict(description, preserving_proto_field_name=True)
        # Same Describe call, unprojected v3 copy when the robot client exposes
        # it.  Never issue a second RPC just to recover the service/management
        # capabilities the legacy projection intentionally drops.
        state = getattr(transport, "_describe_state", None)
        accessor = getattr(state, "RawDescription", None)
        native = accessor() if callable(accessor) else None
        if native is not None:
            public = MessageToDict(native, preserving_proto_field_name=True)
        return description, public, ""
    except _RapError:
        raise
    except Exception as exc:  # noqa: BLE001 - surfaced as a readable error
        return None, None, f"{type(exc).__name__}: {exc}"
    finally:
        if channel is not None:
            try:
                channel.close()
            except Exception:  # noqa: BLE001 - best effort
                pass


def _capability_rows(public: dict, *, catalog: bool = False) -> list[dict]:
    """Flatten the Describe payload into one row per capability instance."""
    rows = []
    for item in _capability_source(public or {}).get("capabilities") or []:
        definition = item.get("definition") or {}
        semantics = definition.get("semantics") or {}
        rows.append({
            "instance_id": item.get("instance_id", ""),
            "capability": item.get("capability", ""),
            "key": f"{item.get('instance_id', '')}.{item.get('capability', '')}",
            "kind": definition.get("kind", ""),
            "access": definition.get("access", ""),
            "profile": definition.get("profile", ""),
            "summary": definition.get("summary", ""),
            "semantics": semantics,
            "verification": item.get("verification", ""),
            "channels": item.get("channels") or [],
            "input_schema": definition.get("input") or {},
            "output_schema": definition.get("output") or {},
            **({field: item[field] for field in ("contract", "binding_digest") if field in item}
               if catalog else {}),
        })
    return rows


def _capability_source(descriptor: dict) -> dict:
    """Accept both protobuf (capabilities) and P0 (rap_capabilities) shapes."""
    if not isinstance(descriptor, dict):
        return {}
    caps = descriptor.get("capabilities")
    if isinstance(caps, (list, tuple)):
        return descriptor
    native = descriptor.get("rap_capabilities")
    if isinstance(native, (list, tuple)):
        return {**descriptor, "capabilities": list(native)}
    return descriptor


def _tool_name(capability: str) -> str:
    """Stable MCP tool name for one capability (same rule as robot_mcp)."""
    safe = re.sub(r"[^a-z0-9_]", "_", str(capability or "").lower())[:40]
    if safe != capability:
        digest = hashlib.sha256(str(capability).encode()).hexdigest()[:8]
        safe = f"{safe}_{digest}"
    name = f"rap_{safe}"
    # Tool names have a hard shape (no leading digit after the prefix is fine).
    return name if _TOOL_NAME_RE.match(name) else f"rap_{hashlib.sha256(name.encode()).hexdigest()[:12]}"


def _expose_reason(row: dict, registry: dict) -> str:
    """Why one capability is (not) handed to Agents as a dynamic tool."""
    if row["kind"] != "action":
        return "not_action"  # state/observation go through rap(op="state"/"obs")
    if row.get("access") and row["access"] != "write":
        return "not_writable"
    if registry["deny_capabilities"] and (
        row["capability"] in registry["deny_capabilities"]
        or row["key"] in registry["deny_capabilities"]
    ):
        return "denied"
    if registry["allow_profiles"] and row["profile"] not in registry["allow_profiles"]:
        return "profile_not_allowed"
    if str(row["verification"]).lower() in {"simulated"}:
        # `simulated` 明确表示「不是真机验证过的能力」：不投递为可直接驱动
        # 机械臂的工具（仍可在 profiles 里看到，并用 rap(op="call") 显式调用）。
        return "simulated"
    return ""


def _runtime_allowed(connection, registry: dict) -> bool:
    runtimes = registry.get("runtimes") or {}
    if not runtimes:
        return True
    return bool(runtimes.get(connection.get("id"), False))


def _catalog(force: bool = False) -> dict:
    """Describe every active RAP runtime (cached for CATALOG_TTL_S)."""
    connections = _connections()
    key = "|".join(
        f"{item['id']}@{item['motion_addr']}" for item in connections
    )
    now = time.time()
    registry = _registry_document()
    cached = _CATALOG.get("value")
    if (not force and cached is not None and cached["registry"] == registry
            and _CATALOG.get("key") == key
            and now - float(_CATALOG.get("at") or 0) <= CATALOG_TTL_S):
        return cached
    runtimes = []
    for connection in connections:
        _, public, error = _describe_once(connection, timeout=min(5.0, CATALOG_TTL_S))
        rows = _capability_rows(public, catalog=True) if public else []
        allowed = _runtime_allowed(connection, registry)
        statuses = _capability_statuses(public or {})
        for row in rows:
            state = statuses.get((row["instance_id"], row["capability"]), {})
            row["availability"] = state.get("availability") or "unknown"
            row["availability_reason"] = state.get("reason") or None
            row["exposed"] = False if not allowed else not _expose_reason(row, registry)
            row["expose_reason"] = (
                "" if row["exposed"]
                else ("runtime_not_delivered" if not allowed else _expose_reason(row, registry))
            )
        runtime_id = ""
        if public is not None:
            runtime_id = str(public.get("runtime_id") or "")
        runtimes.append({
            "id": connection["id"],
            "label": connection["label"],
            "motion_addr": connection["motion_addr"],
            "selected": connection["selected"],
            "connected": public is not None,
            "runtime_id": runtime_id,
            "discovery_error": error or connection.get("discovery_error") or "",
            "delivered": allowed,
            "capabilities": rows,
        })
    value = {
        "ok": True,
        "generated_at_unix_ms": int(now * 1000),
        "runtimes": runtimes,
        "registry": registry,
    }
    _CATALOG.update(at=now, value=value, key=key)
    return value


def rap_catalog_payload(*, force: bool = False) -> dict:
    """Cached catalog (used by the aggregate read face, never takes a lease)."""
    return _catalog(force=force)


def rap_snapshot_payload(*, summary: bool = False) -> dict:
    """RAP view included in the cross-domain snapshot.

    ``summary`` is the cheap branch: no Describe, only the delivery registry and
    the *names* of the tools that the last catalog produced. WebUI refreshes use
    it, so a page polling `/control-plane` never pays three gRPC round-trips.
    """
    if summary:
        registry = _registry_document()
        cached = _CATALOG.get("value") or {}
        tools = []
        for runtime in cached.get("runtimes") or []:
            for row in runtime.get("capabilities") or []:
                if row.get("exposed"):
                    tools.append({"runtime": runtime["id"], "key": row["key"],
                                  "name": _tool_name(row["capability"])})
        return {
            "ok": True,
            "summary": True,
            "generated_at_unix_ms": cached.get("generated_at_unix_ms"),
            "registry": registry,
            "runtimes": [
                {"id": item["id"], "connected": item["connected"],
                 "delivered": item["delivered"], "error": item["discovery_error"]}
                for item in cached.get("runtimes") or []
            ],
            "delivered_tools": tools,
            "hint": "完整能力目录（含 schema/semantics）用 rap(op=\"profiles\")",
        }
    catalog = _catalog()
    return {
        "ok": True,
        "summary": False,
        "generated_at_unix_ms": catalog["generated_at_unix_ms"],
        "registry": catalog["registry"],
        "dynamic_tools": rap_dynamic_tools(registry=catalog["registry"]),
        "runtimes": catalog["runtimes"],
    }


# ------------------------------------------------------- dynamic MCP tools ---

_MCP_DISCOVERY_LOCK = threading.Lock()


def delivered_mcp_tools() -> list[dict]:
    """Read the resident MCP directory without the operator diagnostic inventory."""
    registry = _registry_document()
    if not registry["enabled"] or not registry["dynamic_tool_limit"]:
        return []
    # Explicit delivery needs the full first listing. Concurrent handshakes
    # share the domain's Describe cache, including an offline discovery result.
    with _MCP_DISCOVERY_LOCK:
        return rap_dynamic_tools()["tools"]


def rap_dynamic_tools(*, registry: dict | None = None) -> dict:
    """The exact set of RAP capabilities this deployment delivers as tools.

    Returns `{enabled, limit, tools:[{name, capability, profile, instances,
    input_schema, verification}], not_exposed:[{key, reason}], runtimes}`.

    Ordering is deterministic (runtime id, then capability, then instance) so
    the tool set only changes when the device's `Describe` changes — the MCP
    adapter rebuilds its tool list from this, and tests can freeze it.
    """
    registry = registry or _registry_document()
    catalog = _catalog()
    grouped: dict[tuple[str, str], dict] = {}
    not_exposed: list[dict] = []
    runtimes_out = []
    for runtime in catalog["runtimes"]:
        runtimes_out.append({
            "id": runtime["id"],
            "connected": runtime["connected"],
            "delivered": runtime["delivered"],
            "error": runtime["discovery_error"],
            "capability_count": len(runtime["capabilities"]),
        })
        for row in runtime["capabilities"]:
            if not runtime["delivered"]:
                not_exposed.append({"key": row["key"], "reason": "runtime_not_delivered"})
                continue
            if not row["exposed"]:
                not_exposed.append({"key": row["key"], "reason": row["expose_reason"]})
                continue
            group = grouped.setdefault(
                (runtime["id"], row["capability"]),
                {
                    "runtime": runtime["id"],
                    "runtime_id": runtime["runtime_id"],
                    "capability": row["capability"],
                    "profile": row["profile"],
                    "summary": row["summary"],
                    "instances": [],
                    "input_schema": row["input_schema"],
                    "output_schema": row["output_schema"],
                    "semantics": row["semantics"],
                },
            )
            group["instances"].append({
                "instance_id": row["instance_id"],
                "verification": row["verification"],
                "channels": row["channels"],
                **{key: row[key] for key in ("profile", "summary", "input_schema",
                                              "output_schema", "semantics", "contract",
                                              "binding_digest", "availability", "availability_reason")
                   if key in row},
            })
    tools = []
    # 排序：先按能力名（同能力聚在一起，便于 agent 阅读），再按 runtime 顺序
    # —— runtime 顺序来自 _connections()：selected 排最前，所以去重时保留的是
    # 当前选中的那台设备，而不是字典序碰巧靠前的一条随机 runtime。
    runtime_rank = {runtime["id"]: index
                    for index, runtime in enumerate(catalog["runtimes"])}
    for (_runtime, capability), group in sorted(
            grouped.items(),
            key=lambda item: (item[0][1], runtime_rank.get(item[0][0], 999))):
        tools.append({**group, "name": _tool_name(capability)})
    # 去重：同一台设备常被注册成多条 RAP runtime（同一 motion_addr，例如
    # dual-arm-master-slave 与自动发现的 rap-xxxx），它们会声明**同一批能力**。
    # 若按 runtime 逐条投递，工具名会重复（MCP 侧 add_tool 只能保留一个），却
    # 白占 dynamic_tool_limit 的配额，把真正不同的能力挤成「超出上限」。所以
    # 按 **工具名** 去重，保留排序最靠前的 runtime（selected 优先，见 grouped
    # 的排序来源），其余记入 not_exposed 的 duplicate_capability。
    unique_tools = []
    seen_names = set()
    for tool in tools:
        if tool["name"] in seen_names:
            not_exposed.append({"key": f"{tool['runtime']}.{tool['capability']}",
                                "reason": "duplicate_capability"})
            continue
        seen_names.add(tool["name"])
        unique_tools.append(tool)
    tools = unique_tools
    limit = int(registry["dynamic_tool_limit"])
    if registry["enabled"]:
        exposed = tools[:limit]
        not_exposed.extend(
            {"key": f"{tool['capability']}（超出 dynamic_tool_limit={limit}）",
             "reason": "limit"}
            for tool in tools[limit:]
        )
    else:
        exposed = []
        not_exposed.extend(
            {"key": tool["capability"], "reason": "disabled"} for tool in tools
        )
    return {
        "ok": True,
        "enabled": bool(registry["enabled"]),
        "limit": limit,
        "tools": exposed,
        "candidate_count": len(tools),
        "not_exposed": not_exposed,
        "runtimes": runtimes_out,
        "registry_path": RAP_REGISTRY_PATH,
    }


# ------------------------------------------------------------- operations ---

def _select_runtime(payload: dict):
    """Resolve `payload.runtime` (id) against the System0 connection registry."""
    connections = _connections()
    if not connections:
        raise _RapError(
            "当前 System 0 没有注册任何 RAP runtime；请先在 System 0 面板注册执行层",
            status=409,
            code="no_rap_runtime",
        )
    wanted = str(payload.get("runtime") or payload.get("connection") or "").strip()
    if not wanted and isinstance(payload.get("params"), dict):
        wanted = str(payload["params"].get("runtime")
                     or payload["params"].get("connection") or "").strip()
    if wanted:
        for connection in connections:
            if connection["id"] == wanted:
                return connection
        raise _RapError(f"未知 RAP runtime：{wanted}", status=404, code="runtime_not_found")
    return connections[0]  # selected first (see _connections sort)


# ---------------------------------------------------- operation target pin ---
#
# One new operation resolves exactly once.  Explicit machine_id wins, an
# explicit runtime/connection keeps its established priority, and only when
# neither selector is present do we consult the P1 native-context default.
# A legacy default (None) preserves the historical selected-runtime path.
# Query/cancel/status with an existing action_id/request_id use the pin that
# was recorded at dispatch, never the *next* selection.

_OPERATION_PIN_LIMIT = 512
_OPERATION_PIN_TTL_S = 6 * 3600
_OPERATION_PINS: dict[str, list[dict]] = {}
_OPERATION_PIN_ORDER: list[dict] = []
_OPERATION_PINS_LOCK = threading.Lock()


def _native_default_machine_id() -> str | None:
    """P1 next-task default; legacy returns None, broken config raises."""
    server = _optional_srv()
    getter = getattr(server, "_native_context_default_machine_id", None)
    if not callable(getter):
        return None
    try:
        return getter()
    except Exception as exc:  # noqa: BLE001 - map NativeContextError faithfully
        raise _RapError(
            str(exc),
            status=int(getattr(exc, "status", 503) or 503),
            code=str(getattr(exc, "code", "invalid_native_context")),
        )


def _registered_target(machine_id: str):
    from data_sources.registered_targets import (
        RegisteredTargetError,
        resolve_registered_target,
    )

    registry = _system0_registry()
    if registry is None:
        raise _RapError("System0 注册表不可用", status=503,
                        code="source_unavailable")
    if not callable(getattr(registry, "probe", None)):
        # Probe-less doubles/tests keep the historical explicit-connection path;
        # production registries always expose probe() and get the frozen target.
        return None
    try:
        return resolve_registered_target(registry, machine_id)
    except RegisteredTargetError as exc:
        # Keep the historical explicit-machine code for existing clients.
        code = "runtime_not_found" if exc.code == "unknown_machine_id" else exc.code
        raise _RapError(exc.message, status=exc.status, code=code)


def _connection_from_target(target) -> dict:
    connection = dict(target.connection)
    connection["id"] = target.machine_id
    return connection


def _target_home_declared(target) -> bool:
    descriptor = (target.profile or {}).get("descriptor") or {}
    legacy_flags = descriptor.get("capabilities")
    if isinstance(legacy_flags, dict) and legacy_flags.get("joint_zero_available"):
        return True
    caps = descriptor.get("rap_capabilities")
    if not isinstance(caps, (list, tuple)):
        caps = descriptor.get("capabilities")
    for cap in (caps if isinstance(caps, (list, tuple)) else ()):
        definition = cap.get("definition") or {}
        if (cap.get("capability") == "return_home"
                and definition.get("kind") == "action"):
            return True
    return False


def _explicit_runtime_selector(payload: dict) -> str:
    params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
    return str(payload.get("runtime") or payload.get("connection")
               or params.get("runtime") or params.get("connection") or "").strip()


def _resolve_operation_target(payload: dict, *, require_home: bool = False):
    """Return ``(connection, RegisteredTarget|None, source)`` for one operation."""
    if "machine_id" in payload:
        machine = payload.get("machine_id")
        if not isinstance(machine, str) or not machine.strip():
            raise _RapError("machine_id 必须是非空字符串（未发任何 RPC）",
                            status=400, code="invalid_machine_id")
        target = _registered_target(machine.strip())
        if target is None:
            return _select_runtime({"runtime": machine.strip()}), None, "explicit_machine"
        if require_home and not _target_home_declared(target):
            raise _RapError(
                f"{target.machine_id} 未声明可执行的 return_home 能力；未发送任何动作",
                status=409, code="home_unsupported")
        return _connection_from_target(target), target, "explicit_machine"
    if _explicit_runtime_selector(payload):
        return _select_runtime(payload), None, "explicit_runtime"
    default_id = _native_default_machine_id()
    if default_id:
        target = _registered_target(default_id)
        if target is None:
            return _select_runtime({"runtime": default_id}), None, "native_default"
        if require_home and not _target_home_declared(target):
            raise _RapError(
                f"{target.machine_id} 未声明可执行的 return_home 能力；未发送任何动作",
                status=409, code="home_unsupported")
        return _connection_from_target(target), target, "native_default"
    return _select_runtime(payload), None, "legacy"


def _pin_payload(target) -> dict:
    from data_sources.registered_targets import public_pin

    return dict(public_pin(target))


def _public_target(target) -> dict:
    from data_sources.registered_targets import public_target

    return dict(public_target(target))


def _pin_key(kind: str, value: str) -> str:
    return f"{kind}:{value}"


def _record_matches(record: dict, action_id: str, request_id: str) -> bool:
    """ALL supplied ids must agree with the record; absent ids are wildcards."""
    if action_id and record.get("action_id") not in (None, action_id):
        return False
    if request_id and record.get("request_id") not in (None, request_id):
        return False
    return True


def _target_key(record: dict) -> tuple[str, str]:
    pin = record.get("pin") or {}
    return (
        str(record.get("machine_id") or pin.get("machine_id") or ""),
        str(pin.get("rap_addr") or ""),
    )


def _selector_addr(payload: dict | None) -> str:
    """Canonical motion address for an explicit runtime/connection selector."""
    if not isinstance(payload, dict):
        return ""
    params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
    machine = payload.get("machine_id")
    if isinstance(machine, str) and machine.strip():
        wanted = machine.strip()
    else:
        wanted = str(payload.get("runtime") or payload.get("connection")
                     or params.get("runtime") or params.get("connection")
                     or "").strip()
    if not wanted:
        return ""
    try:
        for connection in _connections():
            if str(connection.get("id") or "") == wanted:
                return str(connection.get("motion_addr") or "").strip()
    except Exception:  # noqa: BLE001 - selector scope is best effort
        pass
    return ""


def _select_candidate(records: list[dict], payload: dict | None) -> dict | None:
    """Narrow colliding records; never pick newest when targets differ."""
    if not records:
        return None
    distinct: dict[tuple[str, str], dict] = {}
    for record in records:
        distinct.setdefault(_target_key(record), record)
    if len(distinct) == 1:
        return next(iter(distinct.values()))
    addr = _selector_addr(payload)
    if addr:
        matching = [record for key, record in distinct.items() if key[1] == addr]
        if len({_target_key(record) for record in matching}) == 1:
            return matching[0]
    raise _RapError(
        "多个已 pin 的 operation 共享 action_id/request_id；"
        "请显式给 runtime 或 machine_id 指定原目标（未发任何 RPC）",
        status=409, code="ambiguous_operation")


def _drop_pin_record(record: dict) -> None:
    for key in record.get("keys") or ():
        bucket = _OPERATION_PINS.get(key)
        if not bucket:
            continue
        bucket[:] = [item for item in bucket if item is not record]
        if not bucket:
            _OPERATION_PINS.pop(key, None)
    _OPERATION_PIN_ORDER[:] = [
        item for item in _OPERATION_PIN_ORDER if item is not record]


def _remember_operation_pin(pin: dict | None, *, action_id: str = "",
                            request_id: str = "") -> None:
    if not isinstance(pin, dict) or not pin:
        return
    now = time.time()
    keys = tuple(key for key in (
        _pin_key("a", action_id) if action_id else "",
        _pin_key("r", request_id) if request_id else "",
    ) if key)
    record = {
        "pin": dict(pin),
        "machine_id": str(pin.get("machine_id") or ""),
        "action_id": action_id or None,
        "request_id": request_id or None,
        "keys": keys,
        "at": now,
    }
    with _OPERATION_PINS_LOCK:
        for key in keys:
            _OPERATION_PINS.setdefault(key, []).append(record)
        _OPERATION_PIN_ORDER.append(record)
        for stale in list(_OPERATION_PIN_ORDER):
            if now - float(stale.get("at") or 0) > _OPERATION_PIN_TTL_S:
                _drop_pin_record(stale)
        while len(_OPERATION_PIN_ORDER) > _OPERATION_PIN_LIMIT:
            _drop_pin_record(_OPERATION_PIN_ORDER[0])


def _lookup_operation_pin(*, action_id: str = "", request_id: str = "",
                          payload: dict | None = None) -> dict | None:
    """Resolve by all supplied ids; ambiguous distinct targets raise 409."""
    now = time.time()
    records: list[dict] = []
    with _OPERATION_PINS_LOCK:
        for key in (_pin_key("a", action_id) if action_id else "",
                    _pin_key("r", request_id) if request_id else ""):
            if not key:
                continue
            for record in _OPERATION_PINS.get(key, ()):
                if now - float(record.get("at") or 0) > _OPERATION_PIN_TTL_S:
                    continue
                if not _record_matches(record, action_id, request_id):
                    continue
                if all(record is not seen for seen in records):
                    records.append(record)
    if records:
        return _select_candidate(records, payload)

    # Existing append-only direct-action journal is the durable fallback.
    try:
        from domains import action_ops

        rows = action_ops.read_action_journal(limit=200).get("rows") or []
    except Exception:  # noqa: BLE001 - journal is an enhancement
        rows = []
    journal_records: list[dict] = []
    for row in rows:
        if action_id and row.get("action_id") != action_id:
            continue
        if request_id and row.get("request_id") != request_id:
            continue
        pin = (row.get("extra") or {}).get("target_pin")
        if isinstance(pin, dict) and pin:
            journal_records.append({
                "pin": pin,
                "machine_id": pin.get("machine_id"),
                "action_id": row.get("action_id"),
                "request_id": row.get("request_id"),
                "at": now,
            })
    return _select_candidate(journal_records, payload)


def _operation_identity(payload: dict) -> tuple[str, str]:
    params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
    return (
        str(payload.get("action_id") or params.get("action_id") or "").strip(),
        str(payload.get("request_id") or params.get("request_id") or "").strip(),
    )


def _selector_same_pin(record: dict, selector_id: str) -> bool:
    """Legacy runtime alias is the same device when its motion addr matches."""
    pinned_addr = str((record.get("pin") or {}).get("rap_addr") or "").strip()
    if not selector_id or not pinned_addr:
        return False
    try:
        for connection in _connections():
            if str(connection.get("id") or "") == selector_id:
                return (str(connection.get("motion_addr") or "").strip()
                        == pinned_addr)
    except Exception:  # noqa: BLE001 - alias check is best effort
        pass
    return False


def _pin_conflict(payload: dict, record: dict | None) -> dict | None:
    if not record:
        return None
    pinned = str(record.get("machine_id") or "")
    if not pinned:
        return None
    if "machine_id" in payload:
        machine = payload.get("machine_id")
        if not isinstance(machine, str) or not machine.strip():
            return _structured_error(
                "invalid_machine_id", "machine_id 必须是非空字符串（未发任何 RPC）",
                400, runtime=pinned)
        requested = machine.strip()
        if requested != pinned and not _selector_same_pin(record, requested):
            return _structured_error(
                "target_mismatch",
                f"该 operation 属于 {pinned}，请求指定了 {requested}；"
                "未向新目标发送任何 RPC",
                409, runtime=pinned)
    runtime = _explicit_runtime_selector(payload)
    if (runtime and runtime != pinned
            and not _selector_same_pin(record, runtime)):
        return _structured_error(
            "target_mismatch",
            f"该 operation 属于 {pinned}，请求指定了 runtime={runtime}；"
            "未向新目标发送任何 RPC",
            409, runtime=pinned)
    return None


def _connection_for_pin(record: dict) -> dict:
    # A platform continuation may retain a private credential-bearing endpoint.
    # The public pin remains sanitized; client JSON cannot provide this record.
    if isinstance(record.get("connection"), dict):
        return dict(record["connection"])
    pin = record.get("pin") or {}
    return {
        "id": str(record.get("machine_id") or pin.get("machine_id") or ""),
        "motion_addr": str(pin.get("rap_addr") or ""),
    }


def _legacy_existing_connection(payload: dict) -> dict:
    """Legacy mode: prefer the active direct action's known SDK endpoint.

    This is the historical pin already published by ``_direct_motion_slot``
    (``_active.direct_address``); only when there is no active address do we
    fall back to the legacy selected runtime.  No new owner/lease is created.
    """
    server = _optional_srv()
    active = dict(getattr(server, "_active", {}) or {}) if server is not None else {}
    address = str(active.get("direct_address") or "").strip()
    if address:
        for connection in _connections():
            if str(connection.get("motion_addr") or "").strip() == address:
                return connection
    return _select_runtime(payload)


def _targets(payload: dict, connection) -> list[dict]:
    raw = payload.get("targets")
    if raw in (None, [], ""):
        return []
    if not isinstance(raw, list):
        raise _RapError("targets 必须是 [{instance_id, capability}] 数组")
    out = []
    for item in raw:
        if not isinstance(item, dict) or set(item) - {"instance_id", "capability", "action"}:
            raise _RapError("targets 每项只允许 instance_id/capability/action")
        instance = str(item.get("instance_id") or "").strip()
        capability = str(item.get("capability") or "").strip()
        if not instance or not capability or "." in capability:
            raise _RapError("targets 每项需要 instance_id 与非空 capability（不含点）")
        out.append({"instance_id": instance, "capability": capability,
                    **({"action": item["action"]} if "action" in item else {})})
    if len({(t["instance_id"], t["capability"]) for t in out}) != len(out):
        raise _RapError("targets 不允许重复的 (instance_id, capability)")
    return out


def _schema_ok(schema, value) -> tuple[bool, str]:
    """Validate one action payload against the advertised JSON Schema.

    A motion preview/execute must never claim validation succeeded when the
    validator is unavailable.  Missing/empty schemas are still permissive (the
    device declared no input contract), but a declared schema always requires a
    real Draft 2020-12 check.
    """
    if not schema:
        return True, ""
    try:
        import jsonschema
        from referencing import Registry
        from referencing.exceptions import Unresolvable
    except ImportError:  # pragma: no cover - optional in minimal images
        return False, (
            "jsonschema 未安装：拒绝在未校验能力 input schema 的情况下预览或执行运动"
        )
    try:
        jsonschema.Draft202012Validator.check_schema(schema)
        jsonschema.Draft202012Validator(schema, registry=Registry()).validate(value)
        return True, ""
    except jsonschema.exceptions.SchemaError as exc:
        return False, f"能力声明的 input schema 无效：{exc.message}"
    except Unresolvable:
        return False, "能力声明的 input schema 引用无法在本地契约中解析"
    except jsonschema.exceptions.ValidationError as exc:
        return False, f"action 不符合能力 schema：{exc.message}"


def _declared_target_groups(rows: list[dict]) -> list[dict]:
    """Declared target sets from one capability's own Describe semantics.

    Only contract-bearing keys count: ``required_instances``, ``arms`` and
    ``target_groups``.  A capability that merely happens to have several
    instances (or whose semantics describe optional/display metadata) must not
    be silently merged into one group by the platform.
    """
    groups: list[dict] = []
    seen: set[tuple[str, ...]] = set()

    def add(source: str, raw) -> None:
        if not isinstance(raw, (list, tuple)):
            return
        members = tuple(sorted({
            str(item).strip() for item in raw if str(item).strip()
        }))
        if not members or members in seen:
            return
        seen.add(members)
        groups.append({"source": source, "instances": list(members)})

    for row in rows:
        semantics = row.get("semantics") or {}
        add("required_instances", semantics.get("required_instances"))
        add("arms", semantics.get("arms"))
        target_groups = semantics.get("target_groups")
        if isinstance(target_groups, (list, tuple)):
            for group in target_groups:
                add("target_groups", group)
    return groups


def _target_group_issue(capability: str, rows: list[dict],
                        target_instances: list[str]) -> dict | None:
    """Reject an under/over-grouped batch before preview success or dispatch.

    Exact membership of one declared group is required.  This is what prevents
    a four-arm Desktop ``return_home`` (or a two-arm trajectory) from being
    dispatched with a single arm while the runtime would still accept the
    request and move only part of the machine.
    """
    groups = _declared_target_groups(rows)
    if not groups:
        return None
    actual = sorted({str(item) for item in target_instances if str(item)})
    allowed = [set(group["instances"]) for group in groups]
    if set(actual) in allowed:
        return None
    expected = [group["instances"] for group in groups]
    return {
        "code": "invalid_target_group",
        "error": (
            f"{capability} 的目标组不完整或不属于该能力声明的组：已给 {actual}；"
            f"必须精确等于以下任一组：{expected}（未发任何 RPC）"
        ),
        "target_group": actual,
        "expected_groups": expected,
        "next": "rap(op=\"describe\") 查看该能力 semantics.required_instances/arms/target_groups",
    }


# ------------------------------------------------------ motion action plan ---

#: Device-side fields the platform may add only when the selected runtime's
#: input schema actually declares them.  Transport timeouts are deliberately
#: not in this set: ``timeout_s`` is a device action field only for contracts
#: such as main-line arm-home, never a generic transport knob.
_HOME_ACTION_FIELDS = ("duration_s", "gripper_open_position", "gripper_open_duration_s")


def _schema_properties(row: dict) -> dict:
    schema = row.get("input_schema") or {}
    properties = schema.get("properties") if isinstance(schema, dict) else None
    return properties if isinstance(properties, dict) else {}


def _group_for_motion(rows: list[dict], *, prefer_largest: bool = True) -> list[str]:
    """Choose the complete target group a high-level action should address.

    Capabilities declare either an exact required set (``required_instances`` /
    ``arms``) or driveable groups (``target_groups``).  Desktop ``return_home``
    declares the four arms as required; main-line arm-home declares two allowed
    groups and the platform historically drives the largest one.  No group
    metadata means "one target per declared instance" for high-level actions.
    """
    groups = _declared_target_groups(rows)
    declared_instances = sorted({row["instance_id"] for row in rows})
    if groups:
        valid = [group["instances"] for group in groups
                 if set(group["instances"]) <= set(declared_instances)]
        if valid:
            if prefer_largest:
                return list(max(valid, key=len))
            return list(valid[0])
        # A schema that asks for instances the runtime did not declare is a
        # device-contract failure; do not silently send a subset.
        return list(groups[0]["instances"])
    return declared_instances


def _home_action_fields(row: dict, params: dict,
                        timeout_s: float) -> tuple[dict, list[str]]:
    """Build only the device fields the home schema actually declares."""
    properties = _schema_properties(row)
    action: dict = {}
    warnings: list[str] = []
    if "duration_s" in properties and params.get("duration_s") not in (None, ""):
        try:
            value = float(params["duration_s"])
        except (TypeError, ValueError):
            raise _RapError("duration_s 必须是数字", code="invalid_argument")
        spec = properties.get("duration_s") or {}
        low = float(spec.get("minimum", value))
        high = float(spec.get("maximum", value))
        action["duration_s"] = max(low, min(high, value))
    if "duration_s" in properties and "duration_s" not in action:
        spec = properties.get("duration_s") or {}
        low = float(spec.get("minimum", 1.0))
        default = params.get("home_duration_s", params.get("duration_s", 2.0))
        try:
            value = float(default)
        except (TypeError, ValueError):
            raise _RapError("home_duration_s/duration_s 必须是数字",
                            code="invalid_argument")
        action["duration_s"] = max(low, min(float(spec.get("maximum", value)), value))
    if "timeout_s" in properties:
        spec = properties.get("timeout_s") or {}
        value = float(spec.get("minimum", 0.1) or 0.1)
        candidate = max(0.1, timeout_s - 5.0)
        maximum = spec.get("maximum")
        if isinstance(maximum, (int, float)) and not isinstance(maximum, bool):
            candidate = min(float(maximum), candidate)
        action["timeout_s"] = max(value, candidate)
    for key in ("gripper_open_position", "gripper_open_duration_s"):
        if key in properties and params.get(key) not in (None, ""):
            try:
                action[key] = float(params[key])
            except (TypeError, ValueError):
                raise _RapError(f"{key} 必须是数字", code="invalid_argument")
    ignored = sorted(set(params) & set(_HOME_ACTION_FIELDS) - set(action))
    for key in ignored:
        warnings.append(f"所选 home schema 未声明 {key}，已忽略该字段")
    return action, warnings


def _home_plan(payload: dict) -> tuple[dict | None, dict | None, int]:
    """Plan a high-level home from the selected runtime's Describe.

    Returns ``(plan, error, status)`` without sending a motion RPC.  The plan is
    exactly the target set/schema fields that confirm will dispatch; it is also
    the source of the preview response, so preview and execution cannot drift
    into different arm groups.
    """
    try:
        connection, registered_target, _source = _resolve_operation_target(
            payload, require_home=True)
    except _RapError as exc:
        return None, _structured_error(exc.code, str(exc), exc.status), exc.status
    try:
        if registered_target is not None:
            public = _capability_source(dict(
                (registered_target.profile or {}).get("descriptor") or {}))
            error = None
        else:
            _description, public, error = _describe_once(connection, timeout=5.0)
    except _RapError as exc:
        return None, _structured_error(
            exc.code, str(exc), exc.status,
            runtime=connection["id"]), exc.status
    if public is None:
        return None, _structured_error(
            "rap_unavailable", error or "Describe 失败，无法规划 home", 502,
            runtime=connection["id"]), 502
    rows = [row for row in _capability_rows(public)
            if row["capability"] == "return_home" and row["kind"] == "action"]
    if not rows:
        return None, _structured_error(
            "capability_unavailable",
            "当前所选 RAP runtime 没有声明可执行的 return_home 能力（未发任何 RPC）",
            409, runtime=connection["id"],
            next="rap(op=\"describe\") 查看该 runtime 的 return_home 能力"), 409
    # Prefer the Desktop profile when it is present; otherwise choose the group
    # declared by the runtime (main-line arm-home) without assuming arm names.
    desktop = [row for row in rows if "desktop-four-arm-home" in str(row.get("profile") or "")]
    selected_rows = desktop or rows
    group = _group_for_motion(selected_rows)
    by_instance = {row["instance_id"]: row for row in selected_rows}
    missing = [instance for instance in group if instance not in by_instance]
    if missing:
        return None, _structured_error(
            "invalid_target_group",
            f"return_home 声明的目标组包含未声明实例：{missing}（未发任何 RPC）",
            409, runtime=connection["id"], expected_group=group), 409
    params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
    try:
        transport_timeout = float(payload.get("transport_timeout_s")
                                  or params.get("transport_timeout_s")
                                  or payload.get("timeout_s")
                                  or params.get("timeout_s") or 70.0)
    except (TypeError, ValueError):
        return None, _structured_error(
            "invalid_argument", "timeout_s 必须是数字", 400), 400
    transport_timeout = max(1.0, min(transport_timeout, 1800.0))
    try:
        action, warnings = _home_action_fields(by_instance[group[0]], params,
                                               transport_timeout)
    except _RapError as exc:
        return None, _structured_error(exc.code, str(exc), exc.status), exc.status
    # All members carry the same contract; if they diverge, schema validation
    # below catches a per-target mismatch instead of guessing.
    targets = [{"instance_id": instance, "capability": "return_home",
                "action": dict(action)} for instance in group]
    request_id = str(payload.get("request_id") or "").strip() or uuid.uuid4().hex
    for target in targets:
        row = by_instance[target["instance_id"]]
        valid, message = _schema_ok(row["input_schema"], target["action"])
        if not valid:
            return None, _structured_error(
                "schema_validation_failed",
                f"{row['key']}: {message}", 400,
                request_id=request_id, runtime=connection["id"],
                target_group=group,
                fix="按该能力 input schema 调整 params；存在问题时不会下发"), 400
    plan = {
        "ok": True,
        "op": "home",
        "preview": True,
        "runtime": connection["id"],
        "request_id": request_id,
        "profile": by_instance[group[0]]["profile"],
        "capability": "return_home",
        "target_group": list(group),
        "targets": [{"instance_id": target["instance_id"],
                     "capability": target["capability"],
                     "profile": by_instance[target["instance_id"]]["profile"],
                     "verification": by_instance[target["instance_id"]]["verification"],
                     "action": target["action"]} for target in targets],
        "action": dict(action),
        "transport_timeout_s": transport_timeout,
        "warnings": warnings,
        "executed": False,
        "dispatched": False,
        "outcome": "not_dispatched",
        "requires_confirmation": True,
        **({"machine_id": registered_target.machine_id,
            "pin": _pin_payload(registered_target)}
           if registered_target is not None else {}),
    }
    return plan, None, 200


_EXECUTED_UNSET = object()


def _structured_error(code: str, message: str, status: int = 400, *,
                      request_id: str = "", dispatched: bool = False,
                      outcome: str | None = None,
                      executed=_EXECUTED_UNSET, **extra) -> dict:
    """Stable motion error envelope shared by preview/execute/status paths."""
    normalized_outcome = outcome or (
        "unknown" if dispatched else "not_dispatched")
    if executed is _EXECUTED_UNSET:
        # Known pre-dispatch failures are false; an uncertain dispatched call
        # stays null rather than claiming it did not execute.
        executed = False if normalized_outcome == "not_dispatched" else None
    body = {
        "ok": False,
        "code": str(code or "error"),
        "error": str(message or code or "error"),
        "request_id": request_id or uuid.uuid4().hex,
        "dispatched": bool(dispatched),
        "outcome": normalized_outcome,
        "terminal": normalized_outcome == "terminal",
        "executed": executed,
        "status": int(status),
    }
    body.update({key: value for key, value in extra.items() if value is not None})
    return body


def _rap_profiles_payload(payload: dict) -> tuple[dict, int]:
    catalog = _catalog(force=bool(payload.get("refresh")))
    registry = catalog["registry"]
    return {
        "ok": True,
        "op": "profiles",
        "generated_at_unix_ms": catalog["generated_at_unix_ms"],
        "registry": registry,
        "dynamic_tools": rap_dynamic_tools(registry=registry),
        "runtimes": catalog["runtimes"],
    }, 200


def _agent_capability_route(item: dict, protocol: str) -> tuple[str, str]:
    definition = item.get("definition") or {}
    kind, access = definition.get("kind"), definition.get("access")
    if not item.get("instance_id") or not item.get("capability") or "." in item["capability"]:
        return "", "invalid_target"
    if item["availability"] == "unavailable":
        return "", "capability_unavailable"
    legacy = protocol == "2" and not access
    if ((kind == "action" and (access == "write" or legacy))
            or (kind == "service" and protocol == "3" and access == "write")):
        return "call", ""
    if access == "read" or (legacy and kind in ("state", "observation")):
        return ("obs" if kind == "observation" else "state"), ""
    return "", "unsupported_access_or_kind"


def _empty_object_valid(schema: dict) -> bool | None:
    """Whether a template's empty input is valid; None for an unverifiable schema."""
    if not schema:
        return True
    try:
        from jsonschema import Draft202012Validator
        from jsonschema.exceptions import SchemaError
        from referencing import Registry
        from referencing.exceptions import Unresolvable
    except ImportError:
        return None
    try:
        Draft202012Validator.check_schema(schema)
        return Draft202012Validator(schema, registry=Registry()).is_valid({})
    except (SchemaError, ValueError, TypeError, Unresolvable):
        return None


def _capability_statuses(source: dict) -> dict:
    return {(row.get("instance_id"), row.get("capability")): row
            for row in (source.get("status") or {}).get("capabilities") or []}


def _agent_describe(public: dict, selector: dict) -> dict:
    """Join contracts and status from the same Describe without another device read."""
    source = _capability_source(public)
    protocol = str(source.get("protocol_version") or "")
    status = source.get("status")
    statuses = _capability_statuses(source)
    capabilities = []
    writes = defaultdict(dict)
    definitions = defaultdict(list)
    action_inputs = {}
    for declaration in source.get("capabilities") or []:
        instance, capability = declaration.get("instance_id"), declaration.get("capability")
        state = statuses.get((instance, capability), {})
        row = {**declaration, "availability": state.get("availability") or "unknown",
               "availability_reason": state.get("reason") or None}
        definition = declaration.get("definition") or {}
        definitions[capability].append(definition)
        # RAP binds parameters into the definition. Keep their relationship
        # without repeating joint tables and other large identical values.
        parameters = declaration.get("parameters") or {}
        semantics = definition.get("semantics") or {}
        shared = [key for key, value in parameters.items()
                  if key in semantics and semantics[key] == value]
        if shared:
            row["parameters_from_semantics"] = shared
            row["parameters"] = {k: v for k, v in parameters.items() if k not in shared}
        capabilities.append(row)
        op, reason = _agent_capability_route(row, protocol)
        if not op:
            row["unmapped_reason"] = reason
            continue
        field = "input" if op == "call" else "read_options"
        schema = definition.get(field) or {}
        accepts_empty = _empty_object_valid(schema)
        if accepts_empty is None:
            row["unmapped_reason"] = f"{field}_unverified"
            continue
        hint = {"schema": "definition." + field, "fill_required": not accepts_empty,
                "required": schema.get("required", [])}
        if op == "call":
            writes[capability][instance] = row
            if schema:
                action_inputs[instance, capability] = hint
            continue
        target = {"instance_id": instance, "capability": capability}
        params = {**selector, "targets": [target]}
        if schema and protocol == "3":
            params["options"] = {}
            row["template_inputs"] = [{"path": "arguments.params.options", **hint}]
        elif not accepts_empty:
            row["unmapped_reason"] = "native_read_options_unsupported"
            continue
        row["call_template"] = {"tool": "rap", "arguments": {"op": op, "params": params}}

    # Group membership is a deployed contract. Never invent missing members
    # or recommend a single-target preview for a synchronized group.
    for capability, members in writes.items():
        groups = _declared_target_groups(definitions[capability])
        for instance, row in members.items():
            instances = next((group["instances"] for group in groups
                              if instance in group["instances"]
                              and members.keys() >= set(group["instances"])), [])
            if groups and not instances:
                row["unmapped_reason"] = "target_group_unavailable"
                continue
            targets = [{"instance_id": member, "capability": capability, "action": {}}
                       for member in instances or [instance]]
            inputs = [{"path": f"arguments.params.targets[{index}].action",
                       "instance_id": target["instance_id"], **hint}
                      for index, target in enumerate(targets)
                      if (hint := action_inputs.get((target["instance_id"], capability)))]
            if inputs:
                row["template_inputs"] = inputs
            row["call_template"] = {"tool": "rap", "arguments": {
                "op": "call", "dry_run": True, "params": {**selector, "targets": targets}}}

    # Contract templates repeat the fully bound per-instance definition; callers
    # needing unbound catalogue templates can request the native view.
    return {
        "view": "agent",
        **{key: source[key] for key in ("protocol_version", "runtime_id", "boot_id",
                                        "devices", "frames", "transforms", "resources",
                                        "relations", "execution")
           if key in source},
        "status": ({**{"healthy": False, "busy": False},
                    **{k: v for k, v in status.items() if k != "capabilities"}}
                   if isinstance(status, dict) else None),
        "capabilities": capabilities,
    }


def _rap_describe_payload(payload: dict) -> tuple[dict, int]:
    view = payload.get("view", "raw")
    if view not in ("raw", "agent"):
        return {"ok": False, "op": "describe", "code": "invalid_view",
                "error": "describe view 必须是 raw 或 agent"}, 400
    connection, registered_target, source = _resolve_operation_target(payload)
    public = None
    # Resolving a registered machine probes its native Describe and pins its
    # identity. Use that same snapshot for the agent view when available.
    if view == "agent" and registered_target is not None:
        public = registered_target.profile_copy().get("descriptor", {}).get("native_view")
    if public is None:
        description, public, error = _describe_once(
            connection, timeout=float(payload.get("timeout_s") or 5.0))
    if public is None:
        return {
            "ok": False,
            "op": "describe",
            "runtime": connection["id"],
            "error": error or "Describe 失败",
            "code": "rap_unavailable",
        }, 502
    if view == "agent":
        selector = ({"runtime": connection["id"]} if source == "explicit_runtime"
                    else {"machine_id": connection["id"]})
        if registered_target is not None and public.get("runtime_id") != registered_target.runtime_id:
            return {"ok": False, "op": "describe", "runtime": connection["id"],
                    "code": "runtime_identity_changed", "error": "Describe 与目标 pin 的 runtime_id 不一致"}, 409
        return {"ok": True, "op": "describe", "runtime": connection["id"],
                **_agent_describe(public, selector),
                **({"target": _public_target(registered_target), "pin": _pin_payload(registered_target)}
                   if registered_target is not None else {})}, 200

    from google.protobuf.json_format import MessageToDict

    legacy = _capability_rows(MessageToDict(description, preserving_proto_field_name=True))
    return {
        "ok": True,
        "op": "describe",
        "runtime": connection["id"],
        "description": public,  # 完整原生 V3 树（全部 cap/devices/catalogues）
        "native_view": public,
        "capabilities": _capability_rows(public),
        "legacy_capabilities": legacy,
        **({"target": _public_target(registered_target),
             "pin": _pin_payload(registered_target)}
           if registered_target is not None else {}),
    }, 200


def _rap_status_payload(payload: dict) -> tuple[dict, int]:
    from google.protobuf.json_format import MessageToDict

    connection, registered_target, _source = _resolve_operation_target(payload)
    channel = None
    try:
        channel, transport = _transport(connection, 3.0)
        status = transport.status(min(5.0, float(payload.get("timeout_s") or 3.0)))
        return {
            "ok": True,
            "op": "status",
            "runtime": connection["id"],
            "status": MessageToDict(status, preserving_proto_field_name=True),
            **({"target": _public_target(registered_target),
                 "pin": _pin_payload(registered_target)}
               if registered_target is not None else {}),
        }, 200
    except _RapError:
        raise
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "op": "status", "runtime": connection["id"],
                "error": f"{type(exc).__name__}: {exc}", "code": "rap_unavailable"}, 502
    finally:
        if channel is not None:
            try:
                channel.close()
            except Exception:  # noqa: BLE001
                pass


def _motion_gateway_snapshot() -> dict:
    """Best-effort gateway/stop state for action-status and error recovery.

    Read-only: no lock is taken across RPC, and an unconfigured/embedded server
    simply reports no gateway instead of making the status call fail.
    """
    server = _optional_srv()
    service = getattr(server, "_command_service", None) if server is not None else None
    if service is None or not hasattr(service, "gateway"):
        return {"available": False}
    try:
        active = dict(getattr(server, "_active", {}) or {})
        address = str(active.get("direct_address")
                      or server._system0_motion_addr() or "")
        snapshot = dict(service.gateway.snapshot(address) or {})
    except Exception as exc:  # noqa: BLE001 - diagnostics only
        return {"available": False, "error": f"{type(exc).__name__}: {exc}"}
    return {
        "available": True,
        "address": address,
        "owner": snapshot.get("owner"),
        "request_id": snapshot.get("request_id"),
        "stopping": bool(snapshot.get("stopping")),
        "blocked": str(snapshot.get("blocked") or ""),
        "stop_unconfirmed": bool(snapshot.get("blocked")),
        "reservation": snapshot.get("reservation"),
        "holder": snapshot.get("holder"),
        "reservation_revoked": bool(snapshot.get("reservation_revoked")),
    }


def _live_action_slot_payload() -> dict:
    """当前动作槽现场：有没有在飞、跑的是哪一趟、卡在哪一步。

    纯读平台内存态（不发 RPC、不取锁），所以可以高频调用。这是
    ``motion_action(action="action_status")`` 的零参数形态——回答
    "现在能不能再下发一条动作"这个 Agent 最常问的问题。
    """
    from domains import status as status_domain

    snapshot = status_domain._snapshot()
    busy = bool(snapshot.get("busy"))
    server = _optional_srv()
    active = dict(getattr(server, "_active", {}) or {}) if server is not None else {}
    gateway = _motion_gateway_snapshot()
    blocked = bool(gateway.get("stop_unconfirmed"))
    reserved = bool(gateway.get("reservation"))
    active_device = bool(gateway.get("owner") or gateway.get("request_id"))
    transition = bool(gateway.get("stopping") or gateway.get("transferring"))
    embedded_unconfigured = getattr(server, '_command_service', None) is None and gateway == {"available": False}
    unavailable = "available" in gateway and gateway.get("available") is not True and not embedded_unconfigured
    accepting = not busy and not blocked and not reserved and not active_device and not transition
    stop_epoch = getattr(server, "_stop_epoch", None) if server is not None else None
    return {
        "ok": True,
        "op": "action_status",
        "scope": "live_slot",
        "busy": busy,
        "accepting_actions": accepting if not unavailable else False,
        "active_task_id": snapshot.get("active_task_id") or active.get("task_id"),
        "active_instruction": snapshot.get("active_instruction"),
        "active_plan_step": snapshot.get("active_plan_step"),
        "active_source": snapshot.get("active_source"),
        "active_request_id": active.get("direct_request_id"),
        "active_action_id": active.get("direct_action_id"),
        "active_purpose": active.get("direct_purpose"),
        "paused": snapshot.get("paused"),
        "human_hold": snapshot.get("human_hold"),
        "stop_epoch": stop_epoch,
        "gateway": gateway,
        "ownership_known": not unavailable,
        "blocked": blocked,
        "stop_unconfirmed": blocked,
        "outcome": ("unknown" if blocked or unavailable else
                    ("active" if busy or active_device or transition else
                     "reserved" if reserved else "idle")),
        "terminal": False,
        "note": ("当前没有在飞任务，可以下发。" if accepting and not unavailable else
                 "执行设备仍有控制预留；等待其原 owner 完成停止与释放，不能以平台 idle 绕过。"
                 if reserved and not blocked and not busy else
                 "执行设备控制状态不可读，不能证明可下发。" if unavailable and not busy else
                 ("上一次停止未确认：不要 resume 或重新下发；请再次 stop 直到 "
                  "gateway.blocked 清空，再查 action_status。"
                  if blocked else
                  "有任务在飞——独立动作执行会 409；要抢占先 stop/takeover，"
                  "或改用 motion_run(mode=\"queue\") 排队。")),
        "next": ('要查某一批具体轨迹执行到第几步，带 params={"action_id": ...} '
                 '再调一次（会向机器人发 State.GetStatus）'),
        "retry": ({"stop": "motion_action(action=\"stop\", params={\"wait_s\": 5})"}
                  if blocked else None),
    }


def _direct_action_status_body(local: dict, *, action_id: str,
                              request_id: str, scope: str) -> dict:
    """Build the RAP-shaped response for a platform direct-action receipt."""
    gateway = _motion_gateway_snapshot()
    blocked = bool(gateway.get("stop_unconfirmed"))
    unavailable = "available" in gateway and gateway.get("available") is not True
    state = str(local.get("status") or "unknown").lower()
    terminal = bool(local.get("terminal"))
    outcome = str(local.get("outcome") or
                  ("terminal" if terminal else "unknown")).lower()
    if state in {"dispatched", "uncertain", "unavailable"}:
        outcome = "unknown"
    if blocked and not terminal:
        outcome = "unknown"
    next_step = None
    if state in {"running", "dispatched"}:
        target = action_id or request_id
        key = "action_id" if action_id else "request_id"
        next_step = {"poll": (
            "motion_action(action=\"action_status\", params={"
            f"\"{key}\": \"{target}\"}})")}
        if outcome == "unknown" or blocked:
            next_step["stop"] = (
                "motion_action(action=\"stop\", params={\"wait_s\": 5})")
    elif outcome == "unknown" or blocked:
        next_step = {
            "stop": "motion_action(action=\"stop\", params={\"wait_s\": 5})",
            "status": (
                "motion_action(action=\"action_status\", params={"
                f"\"action_id\": \"{action_id}\"}})"),
        }
    return {
        "ok": True,
        "op": "action_status",
        "scope": scope,
        "source": local.get("source"),
        "runtime": local.get("runtime") or "platform-direct",
        "query": {"action_id": action_id or None,
                  "request_id": request_id or None},
        "request_id": local.get("request_id") or request_id or action_id,
        "action_id": local.get("action_id") or action_id or None,
        "idempotency_key": local.get("idempotency_key"),
        # Keep the RAP action_status shape (`status` is an object).
        "status": {
            "status": state,
            "action_id": local.get("action_id") or action_id or None,
            "request_id": local.get("request_id") or request_id or None,
            "executed_steps": local.get("executed_steps"),
            "error": local.get("error") or "",
        },
        "state": state,
        "terminal": terminal,
        "outcome": outcome,
        "executed": local.get("executed"),
        "dispatched": local.get("dispatched", True),
        "started_unix_ms": local.get("started_unix_ms"),
        "finished_unix_ms": local.get("finished_unix_ms"),
        "executed_steps": local.get("executed_steps"),
        "result": local.get("result"),
        "receipt": local.get("receipt"),
        "error": local.get("error") or "",
        "gateway": gateway,
        "ownership_known": not unavailable,
        "blocked": blocked,
        "stop_unconfirmed": blocked,
        "next": next_step,
    }


def _action_status_payload(payload: dict) -> tuple[dict, int]:
    """查一次动作的当前/最终状态（RAP ``State.GetStatus``，按 action_id 或 request_id）。

    为什么需要它（2026-10-26 现场评估）：``motion_action(action="action_status")``
    此前被映射成 ``rap(op="status")``（runtime 健康 + 能力目录），Agent 想确认
    「我刚下发的那批轨迹跑完没有 / 执行到第几步 / 终态是什么」时只能干等或盲猜。
    这里直接问 RAP runtime——与 ``rap(op="call")`` 回执里的 action_id 配套使用。
    平台侧 gateway 的 blocked/stop_unconfirmed 会同时返回，避免把「未知停」当成
    「可以继续」。
    """
    from google.protobuf.json_format import MessageToDict

    action_id = str(payload.get("action_id") or "").strip()
    request_id = str(payload.get("request_id") or "").strip()
    if not action_id and not request_id:
        return _structured_error(
            "invalid_argument",
            "需要 action_id 或 request_id（取自 motion_run / rap(op=call) 的回执）",
            400), 400

    # A direct motion_run execute is a platform action, not necessarily a RAP
    # runtime action.  The durable SQLite claim ledger is the single source of
    # truth and MUST be consulted first.  Only when it has no row may we fall
    # back to the historical successful journal or the inference-only marker.
    from domains import action_ops
    try:
        durable = action_ops.lookup_action_execution(
            action_id=action_id, request_id=request_id)
    except Exception as exc:  # noqa: BLE001 - storage failure is unknown, not absent
        durable = {"ok": False, "status": "unavailable",
                   "error": f"{type(exc).__name__}: {exc}"}
    if not durable.get("ok", True) or durable.get("status") == "unavailable":
        # A storage outage cannot prove the action was never dispatched.
        return {
            "ok": False,
            "op": "action_status",
            "scope": "platform_direct_durable",
            "source": "direct_action_sqlite",
            "code": "action_status_unavailable",
            "status": 503,
            "error": (durable.get("error")
                      or "幂等执行台账不可用；无法判断是否已下发"),
            "request_id": request_id or action_id,
            "action_id": action_id or None,
            "executed": None,
            "dispatched": None,
            "outcome": "unknown",
            "terminal": False,
            "next": ("检查平台数据目录/磁盘后重试 action_status；"
                     "不要把存储不可用当成未执行，也不要重试动作"),
        }, 503
    if durable.get("found"):
        receipt = (durable.get("receipt")
                   if isinstance(durable.get("receipt"), dict) else {})
        state = str(durable.get("status") or receipt.get("status") or "unknown")
        local = {
            "source": "direct_action_sqlite",
            "action_id": durable.get("action_id") or receipt.get("action_id"),
            "request_id": durable.get("request_id") or receipt.get("request_id"),
            "idempotency_key": (durable.get("idempotency_key")
                                or receipt.get("idempotency_key")),
            "status": state,
            "terminal": bool(durable.get("terminal")),
            "executed": receipt.get("executed"),
            "dispatched": receipt.get("dispatched", True),
            "outcome": ("unknown" if state in {"dispatched", "uncertain"}
                        else "terminal"),
            "error": receipt.get("error"),
            "started_unix_ms": receipt.get("started_unix_ms"),
            "finished_unix_ms": receipt.get("finished_unix_ms"),
            "executed_steps": receipt.get("executed_steps"),
            "result": receipt.get("result"),
            "receipt": receipt,
        }
        return _direct_action_status_body(
            local, action_id=action_id, request_id=request_id,
            scope="platform_direct_durable"), 200
    historical = action_ops.lookup_historical_action_status(
        action_id=action_id, request_id=request_id)
    if historical is not None:
        if historical.get("inference_only"):
            return _structured_error(
                "action_not_executed",
                "该 action_id 只有推理记录，没有直驱执行回执；不要把它当成已执行",
                404, request_id=request_id or action_id,
                action_id=action_id or historical.get("action_id"),
                inference_only=True, executed=False, dispatched=False,
                outcome="not_dispatched", terminal=True,
                next=(f"motion_run(mode=\"execute\", action_id=\""
                      f"{action_id or historical.get('action_id')}\", confirm=true)")), 404
        return _direct_action_status_body(
            historical, action_id=action_id, request_id=request_id,
            scope="platform_direct_journal"), 200
    # A local `act-...` id with no durable claim, no historical execute row and
    # no inference record is a useful 404, not a RAP lookup that could
    # accidentally find an unrelated runtime action with the same string.
    try:
        import action_chunks
        local_platform_id = bool(action_id and action_chunks.valid_action_id(action_id))
    except Exception:  # noqa: BLE001 - optional import must not hide RAP path
        local_platform_id = False
    if local_platform_id:
        return _structured_error(
            "action_not_found",
            ("没有找到该平台直驱动作的执行回执或推理记录（可能已过期，"
             "或从未 execute）；未伪造成功"),
            404, request_id=request_id or action_id, action_id=action_id,
            executed=False, dispatched=False, outcome="not_dispatched",
            terminal=True,
            next=("先用 motion_run(mode=\"infer\") 生成 action_id，再 "
                  "motion_run(mode=\"execute\", action_id=..., confirm=true)；"
                  "不要用推理 ID 当作已执行")), 404

    try:
        from cerebellum_robot.rap_protocol import rap_pb2 as pb
        from cerebellum_robot.rap_transport import RapTransport
    except ImportError as exc:  # pragma: no cover - deployment dependent
        return _structured_error(
            "robot_package_unavailable", f"机器人包不可用：{exc}", 503,
            request_id=str(payload.get("request_id") or ""),
            next="安装 cerebellum_robot 后重试"), 503

    try:
        record = _lookup_operation_pin(
            action_id=action_id, request_id=request_id, payload=payload)
    except _RapError as exc:
        return _structured_error(
            exc.code, str(exc), exc.status,
            need_explicit_runtime=(exc.code == "ambiguous_operation")), exc.status
    conflict = _pin_conflict(payload, record)
    if conflict is not None:
        return conflict, int(conflict.get("status") or 409)
    if record:
        connection = _connection_for_pin(record)
        resolution = "local_operation"
    elif "machine_id" in payload or _explicit_runtime_selector(payload):
        try:
            connection = _resolve_operation_target(payload)[0]
        except _RapError as exc:
            return _structured_error(exc.code, str(exc), exc.status), exc.status
        resolution = "explicit_runtime"
    else:
        try:
            native_id = _native_default_machine_id()
        except _RapError as exc:
            return _structured_error(exc.code, str(exc), exc.status), exc.status
        if native_id:
            return _structured_error(
                "unknown_operation",
                "native context 已选，但本地没有该 operation 的目标 pin；"
                "请显式给 runtime/machine_id 指定原目标，"
                "不会把查询/取消重定向到下一选择",
                404, request_id=request_id or action_id,
                need_explicit_runtime=True), 404
        # Legacy operation without a pin keeps the historical known SDK pin.
        try:
            connection = _legacy_existing_connection(payload)
        except _RapError as exc:
            return _structured_error(exc.code, str(exc), exc.status), exc.status
        resolution = "legacy_existing"
    pinned = dict(record.get("pin") or {}) if record else None
    channel = None
    try:
        channel = _channel(connection, 3.0)
        transport = RapTransport(channel, address=connection["motion_addr"])
        query = (pb.ActionQuery(action_id=action_id) if action_id
                 else pb.ActionQuery(request_id=request_id))
        status = transport.action_status(
            query, timeout=min(10.0, float(payload.get("timeout_s") or 5.0)))
        body = MessageToDict(status, preserving_proto_field_name=True,
                             always_print_fields_with_no_presence=True)
        result = body.pop("result", None)
        if isinstance(result, dict):
            body["result"] = result
        state = str(body.get("status") or "").lower()
        terminal = state in {"succeeded", "failed", "cancelled"}
        receipt = (result.get("receipt") or {}) if isinstance(result, dict) else {}
        cleanup_unconfirmed = isinstance(receipt, dict) and receipt.get("cleanup_unconfirmed") is True
        gateway = _motion_gateway_snapshot()
        blocked = bool(gateway.get("stop_unconfirmed"))
        return {
            "ok": True,
            "op": "action_status",
            "runtime": connection["id"],
            "resolution": resolution,
            "query": {"action_id": action_id or None,
                      "request_id": request_id or None},
            "request_id": request_id or str(body.get("request_id") or ""),
            "status": body,
            "state": state or None,
            "terminal": terminal,
            "outcome": ("terminal" if terminal else
                        ("unknown" if blocked or state == "unknown" else "running")),
            "gateway": gateway,
            "blocked": blocked,
            "stop_unconfirmed": blocked or cleanup_unconfirmed,
            "next": ({"stop": "motion_action(action=\"stop\", params={\"wait_s\": 5})"}
                     if blocked else None),
            **({"target_pin": pinned} if pinned else {}),
        }, 200
    except _RapError as exc:
        return _structured_error(
            exc.code, str(exc), exc.status,
            request_id=request_id, runtime=connection["id"],
            next="rap(op=\"status\") 检查 runtime 后再查"), exc.status
    except Exception as exc:  # noqa: BLE001
        return _structured_error(
            "rap_read_failed", f"{type(exc).__name__}: {exc}", 502,
            request_id=request_id, runtime=connection["id"],
            outcome="unknown", dispatched=False,
            next="检查 runtime 可达性后重试；不要把未知状态当成已停止"),
    finally:
        if channel is not None:
            try:
                channel.close()
            except Exception:  # noqa: BLE001
                pass


def _unavailable_read_targets(connection, targets) -> list[tuple[str, str]]:
    """哪些 (instance_id, capability) 不在**这台机**已声明的能力里。

    只做本机账本比对，绝不为了校验再发一次 gRPC——读面本来就是延迟敏感路径。
    用 ``rap(op="status")`` 同源的刷新缓存；拿不到清单（空）时返回空列表 =
    不拦，宁可让机器人自己拒，也不要把"查不到"当成"不存在"。
    """
    if not targets:
        return []
    declared: dict[str, set[str]] = {}
    readable: dict[str, set[str]] = {}
    saw_access = False
    try:
        runtime_filter = str((connection or {}).get("id") or "")
        for runtime in rap_snapshot_payload(summary=False).get("runtimes") or []:
            if runtime_filter and runtime.get("id") != runtime_filter:
                continue
            for row in runtime.get("capabilities") or []:
                instance = str(row.get("instance_id") or "")
                capability = str(row.get("capability") or "")
                if instance and capability:
                    declared.setdefault(instance, set()).add(capability)
                    access = row.get("access")
                    if isinstance(access, str) and access:
                        saw_access = True
                    if access == "read":
                        readable.setdefault(instance, set()).add(capability)
    except Exception:  # noqa: BLE001 — 校验是增强，取不到账本就放行
        return []
    if not declared:
        return []
    return [(t["instance_id"], t["capability"]) for t in targets
            if t["capability"] not in declared.get(t["instance_id"], set())
            or (saw_access and t["capability"] not in readable.get(t["instance_id"], set()))]


def _validate_read_options(public, targets, options):
    """The v3 Read RPC applies one options object to every selected target."""
    if public.get("protocol_version") != "3":
        raise _RapError("RAP v3 is required for Read.options", code="read_options_unsupported")
    try:
        from jsonschema import Draft202012Validator
        from jsonschema.exceptions import SchemaError
        from referencing import Registry
        from referencing.exceptions import Unresolvable
    except ImportError as exc:
        raise _RapError("Read.options schema validation is unavailable",
                        code="read_options_unverified", status=503) from exc
    definitions = {(row["instance_id"], row["capability"]): row.get("definition") or {}
                   for row in public.get("capabilities") or []}
    for target in targets:
        key = (target["instance_id"], target["capability"])
        definition = definitions.get(key, {})
        if definition.get("access") != "read":
            raise _RapError(f"{key} is not a declared readable target", code="capability_unavailable")
        # RAP uses a closed empty object for a missing/empty read_options schema.
        schema = definition.get("read_options") or {"type": "object", "additionalProperties": False}
        try:
            Draft202012Validator.check_schema(schema)
            validator = Draft202012Validator(schema, registry=Registry())
            issue = next(validator.iter_errors(options), None)
        except (SchemaError, Unresolvable, ValueError, TypeError) as exc:
            raise _RapError(f"{key} read_options schema: {exc}", code="invalid_read_options_schema") from exc
        if issue:
            raise _RapError(f"{key} read options: {issue.message}", code="invalid_read_options")


def _read_frame_payload(payload: dict, *, observation: bool) -> tuple[dict, int]:
    from google.protobuf.json_format import MessageToDict

    try:
        from cerebellum_robot.rap_protocol import rap_pb2 as pb
        from cerebellum_robot.rap_transport import RapTransport
    except ImportError as exc:  # pragma: no cover - deployment dependent
        return {"ok": False, "op": "obs" if observation else "state",
                "error": f"机器人包不可用：{exc}", "code": "robot_package_unavailable"}, 503

    has_options = "options" in payload
    options = payload.get("options")
    if has_options and not isinstance(options, dict):
        raise _RapError("Read options must be a JSON object", code="invalid_read_options")
    connection, registered_target, _source = _resolve_operation_target(payload)
    targets = _targets(payload, connection)
    if any("action" in target for target in targets):
        raise _RapError("读取 targets 只允许 instance_id/capability")
    environment = (not observation and
                   targets == [{"instance_id": "environment", "capability": "description"}])
    if environment and not has_options:
        # Environment metadata shares the resident Store, with native options
        # and timestamps preserved independently of fresh sensor subscriptions.
        channel = None
        try:
            channel = _channel(connection, 5.0)
            transport = RapTransport(channel, address=connection["motion_addr"])
            description = transport.env_read("Describe", timeout=min(
                15.0, float(payload.get("timeout_s") or 5.0)))
            return {
                'ok': True, 'op': 'state', 'runtime': connection['id'],
                'request': {'targets': targets},
                'environment': description,
                **({'target': _public_target(registered_target),
                     'pin': _pin_payload(registered_target)}
                   if registered_target is not None else {}),
            }, 200
        except _RapError:
            raise
        except Exception as exc:  # noqa: BLE001
            return {'ok': False, 'op': 'state', 'runtime': connection['id'],
                    'request': {'targets': targets},
                    'error': f'{type(exc).__name__}: {exc}', 'code': 'rap_read_failed'}, 502
        finally:
            if channel is not None:
                try:
                    channel.close()
                except Exception:  # noqa: BLE001
                    pass
    public = None
    if has_options or (observation and not targets):
        if registered_target is not None:
            public = registered_target.profile_copy().get("descriptor", {}).get("native_view")
        if public is None:
            _, public, error = _describe_once(connection, timeout=5.0)
        if public is None:
            return {"ok": False, "op": "obs" if observation else "state",
                    "error": error, "code": "rap_unavailable"}, 502
        if not targets:
            kind = "observation" if observation else "state"
            targets = [{"instance_id": row["instance_id"], "capability": row["capability"]}
                       for row in _capability_rows(public) if row["kind"] == kind]
            if not targets:
                return {"ok": False, "op": "obs" if observation else "state",
                        "error": f"RAP has no {kind} capabilities", "code": "capability_unavailable"}, 400
        if has_options:
            _validate_read_options(public, targets, options)
    # 能力名先在本机校验（2026-10-27）：把 get_state 这种拼错的名字发到机器人
    # 那边会被快速拒绝，但回来是一个 502 + gRPC 堆栈——看起来像平台或机械臂
    # 挂了，实际只是参数错。平台自己就存着每台机的能力清单，没理由不先查。
    # 只在**这台机上已声明能力**的前提下才拦；清单为空（runtime 刚注册/不可达）
    # 时放行，避免把"查不到"误判成"没有"。
    unavailable = [] if has_options else _unavailable_read_targets(connection, targets)
    if unavailable:
        return {"ok": False, "op": "obs" if observation else "state",
                "runtime": connection["id"], "code": "capability_unavailable",
                "error": "这些 (instance_id, capability) 没在这台 RAP 机上声明："
                         + "、".join(f"{i}.{c}" for i, c in unavailable)
                         + "（未发任何 RPC）",
                "expected_capability": "obs" if observation else "state",
                "next": "rap(op=\"status\") 看这台机真正提供的能力与实例名"}, 400
    age = payload.get("max_age_ms")
    skew = payload.get("max_skew_ms")
    request = {
        "targets": targets,
        "max_age_ms": int(500 if age in (None, "") else age),
        "max_skew_ms": int(100 if skew in (None, "") else skew),
        **({"options": options} if has_options else {}),
    }
    channel = None
    try:
        from cerebellum_robot import platform_observations as pool
        resident = pool.configured()
        if resident and public is None:
            public = _describe_once(connection, timeout=5.0)[1]
        definitions = {(row["instance_id"], row["capability"]): row["definition"]
                       for row in (public or {}).get("capabilities", [])}
        metadata = any(definitions.get((target["instance_id"], target["capability"]), {}).get("kind")
                       not in ("state", "observation") for target in targets)
        timeout = min(15.0, float(payload.get("timeout_s") or 5.0))
        if has_options or (resident and metadata):
            from cerebellum_robot.rap_v3_protocol import rap_pb2 as v3
            query = v3.ReadRequest(targets=[v3.TargetRef(**target) for target in targets],
                                   max_age_ms=request["max_age_ms"], max_skew_ms=request["max_skew_ms"])
            if has_options:
                query.options.SetInParent()
                try:
                    query.options.update(options)
                    encoded = MessageToDict(query.options)
                except (TypeError, ValueError, OverflowError) as exc:
                    raise _RapError("Read options must be representable as a RAP Struct",
                                    code="invalid_read_options") from exc
                if encoded != options:
                    raise _RapError("Read options cannot be represented losslessly as a RAP Struct",
                                    code="invalid_read_options")
            if resident:
                frame = pool.native_read(connection["motion_addr"], query, timeout=min(10.0, timeout),
                                         exact=has_options)
            else:
                from cerebellum_robot.rap_connection import native_read_once
                from cerebellum_robot.rap_v3_protocol import rap_pb2_grpc as rpc
                channel = _channel(connection, timeout)
                frame = native_read_once(rpc.RAPStub(channel), query, timeout=timeout)
        else:
            channel = _channel(connection, timeout)
            transport = RapTransport(channel, address=connection["motion_addr"])
            frame = transport._once(  # noqa: SLF001 - same shared reader as GetState
                transport.state.Read, [pb.TargetRef(**t) for t in targets], timeout,
                max_age_ms=request["max_age_ms"], max_skew_ms=request["max_skew_ms"],
            )
        return {
            "ok": True,
            "op": "obs" if observation else "state",
            "runtime": connection["id"],
            "request": request,
            **({"environment": MessageToDict(frame.samples[0].values)} if environment else {}),
            "frame": MessageToDict(frame, preserving_proto_field_name=True,
                                   always_print_fields_with_no_presence=True),
            **({"target": _public_target(registered_target),
                 "pin": _pin_payload(registered_target)}
               if registered_target is not None else {}),
        }, 200
    except _RapError:
        raise
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "op": "obs" if observation else "state",
                "runtime": connection["id"], "request": request,
                "error": f"{type(exc).__name__}: {exc}", "code": "rap_read_failed"}, 502
    finally:
        if channel is not None:
            try:
                channel.close()
            except Exception:  # noqa: BLE001
                pass


_RAP_CONTROL_ONLY_CAPABILITIES = frozenset({
    "set_action_paused", "cancel_action", "start_recording",
    "stop_recording", "get_recording_status",
})
_EPISODE_BUDGET_PROFILE = "rap://management/simulation/set-episode-budget/v1"


def _execute_rap_call(connection, targets, *, request_id: str, timeout_s: float,
                      preview: dict, actor: str = "",
                      motion_owner: bool = True,
                      live_episode_budget: bool = False,
                      target_pin: dict | None = None) -> tuple[dict, int]:
    """Dispatch one validated batch through the hardened platform gateway.

    Raw RAP is a public motion route: it must use the same scoped worker owner,
    run admission and stop gate as direct/dynamic actions.  Control-only
    capabilities (pause/cancel/recording) are deliberately exempt from the
    single-motion slot so they can still reach an action that already owns it;
    they remain behind the control-plane run gate. A live episode budget also
    bypasses the run mutex so the simulator can apply it between ticks.
    A transport failure after
    dispatch is reported as ``outcome=unknown`` rather than "not dispatched",
    because the runtime may have accepted the stream before the exception
    surfaced.
    """
    from google.protobuf.json_format import MessageToDict
    from domains import action_ops
    from contextlib import nullcontext

    started = time.time()
    channel = None
    dispatched = False
    execute_entered = False
    elapsed_ms = 0.0
    reason = ""
    try:
        guard_options = {"serialize": False} if live_episode_budget else {}
        with _srv()._control_guarded(("run",), actor=actor, **guard_options):
            slot_ctx = (
                action_ops._direct_motion_slot(
                    actor=actor, address=connection["motion_addr"],
                    request_id=request_id, purpose="rap_call")
                if motion_owner else nullcontext(None)
            )
            with slot_ctx as slot:
                from cerebellum_robot.rap_transport import RapTransport
                channel = _channel(connection, 5.0)
                transport = RapTransport(
                    channel, address=connection["motion_addr"],
                    command_routing=(slot or {}).get("routing"))
                if target_pin:
                    # Publish on the existing slot/observer for the duration of
                    # the call; the durable journal copy is written by the caller.
                    if isinstance(slot, dict):
                        slot["target_pin"] = target_pin
                    active = getattr(_srv(), "_active", None)
                    if isinstance(active, dict) and not live_episode_budget:
                        active["direct_target_pin"] = target_pin
                # From here on the stream may have reached admission and the
                # runtime.  Never downgrade this to "not dispatched" based only
                # on a later ControlError code.
                dispatched = True
                execute_entered = True
                status, elapsed_ms, reason = transport.execute(
                    targets, request_id=request_id, timeout=timeout_s,
                    preempt_check=(_srv()._preempt_check()
                                   if not live_episode_budget and hasattr(_srv(), "_preempt_check")
                                   else None),
                )
                result = MessageToDict(
                    status, preserving_proto_field_name=True,
                    always_print_fields_with_no_presence=True)
    except Exception as exc:  # noqa: BLE001 - every failure is a typed motion result
        code = str(getattr(exc, "code", "") or "").strip()
        status_code = int(getattr(exc, "status", 0) or 0)
        # Gateway ControlError carries a stable code but no HTTP status.  Map
        # ownership/busy/unknown-stop failures explicitly instead of folding
        # them into a generic 503 "dispatch failed".
        if code and not status_code:
            if code in {"control_busy", "control_reserved", "owner_mismatch",
                        "owner_revoked", "stop_unconfirmed", "run_busy",
                        "execution_cancelled", "request_id_changed",
                        "request_id_required", "control_endpoint_unavailable"}:
                status_code = 409
            elif code in {"closed", "unregistered_device", "transport_unavailable"}:
                status_code = 503
            else:
                status_code = 502
        # Only exceptions raised before transport.execute() entered are known
        # pre-dispatch.  owner_revoked/control_busy/stop_unconfirmed can also be
        # raised mid-stream by the command proxy; those keep dispatched=true.
        pre_dispatch = not execute_entered
        if pre_dispatch and code in {"control_busy", "control_reserved",
                                     "owner_mismatch", "owner_revoked",
                                     "stop_unconfirmed", "run_busy"}:
            dispatched = False
        # Uncertain/preempted outcomes must not advertise a blind retry.
        retry = bool(pre_dispatch and code in {
            "run_busy", "control_busy", "control_reserved"})
        if code and status_code:
            return {
                **preview,
                **_structured_error(
                    code, str(exc), status_code, request_id=request_id,
                    dispatched=dispatched, outcome=(
                        "unknown" if dispatched else "not_dispatched"),
                    runtime=connection.get("id"), retry=retry),
                "executed": (False if not dispatched else None),
                "requires_confirmation": False,
                "next": ("先 motion_action(action=\"stop\", params={\"wait_s\": 5}) "
                         "再查 action_status；不要直接重试" if code == "stop_unconfirmed"
                         else None),
            }, status_code
        if not dispatched:
            return {
                **preview,
                **_structured_error(
                    "dispatch_failed", f"{type(exc).__name__}: {exc}", 503,
                    request_id=request_id, outcome="not_dispatched",
                    runtime=connection.get("id"), retry=True),
                "executed": False,
                "requires_confirmation": False,
                "next": ("检查 rap(op=\"status\") 与命令服务后重试；"
                         "本次未拿到任何执行归属，动作未下发"),
            }, 503
        return {
            **preview,
            **_structured_error(
                "outcome_unknown", f"{type(exc).__name__}: {exc}", 504,
                request_id=request_id, dispatched=True, outcome="unknown",
                runtime=connection.get("id"),
            next=("预算可能已经修改：先读取当前 environment.state 确认" if live_episode_budget else
                  "动作可能已经下发：先 motion_action(action=\"stop\", "
                      "params={\"wait_s\": 5}) 再查 action_status，"
                      "不要直接确认重试")),
            "executed": None,
            "requires_confirmation": False,
        }, 504
    finally:
        if channel is not None:
            try:
                channel.close()
            except Exception:  # noqa: BLE001
                pass

    finished = time.time()
    status_text = str(result.get("status") or "").lower()
    ok = status_text == "succeeded"
    terminal = True
    body = {
        **preview,
        "ok": ok,
        "preview": False,
        "executed": True,
        "requires_confirmation": False,
        "dispatched": True,
        "outcome": "terminal",
        "terminal": terminal,
        "request_id": result.get("request_id") or request_id,
        "status": result.get("status"),
        "action_id": result.get("action_id"),
        "accepted_sequence": result.get("accepted_sequence"),
        "executed_sequence": result.get("executed_sequence"),
        "result": result,
        "error": result.get("error") or reason or "",
        "latency_ms": round((finished - started) * 1000, 3),
        "stream_ms": elapsed_ms,
        "next": None,
    }
    if not ok:
        body["code"] = ("motion_cancelled" if status_text == "cancelled"
                        else "motion_failed")
        # A preempted/cancelled stream is not a retryable failure.
        body["retry"] = status_text == "failed"
    return body, (200 if ok else 502)


def _rap_call_payload(payload: dict, *, actor: str = "",
                      _operation_pin: dict | None = None) -> tuple[dict, int]:
    """Preview or execute ONE synchronized RAP action batch.

    Validation happens against the selected runtime's Describe *before* a
    preview is called successful and before any dispatch: capability ownership,
    declared target-group completeness and the advertised JSON schema.  A
    preview with problems never offers a confirm next-step.

    A registered machine may name its declaration directly instead of building
    ``targets``:

        {"machine_id": "...", "instance_id": "...", "capability": "...",
         "input": {...}, "confirm": true}

    The raw input is passed through unchanged to the declared capability.  This
    path deliberately performs no unit/frame/gripper/14-D interpretation; the
    runtime's own input schema and target groups decide validity.
    """
    forged = sorted(str(key) for key in payload
                    if str(key).startswith("_pin")
                    or str(key) in {"_operation_pin"})
    if forged:
        return _structured_error(
            "invalid_argument",
            "不接受内部 pin 字段：" + ", ".join(forged) + "（未发任何 RPC）",
            400, request_id=str(payload.get("request_id") or "") or None), 400
    has_machine_id = "machine_id" in payload
    machine_id = payload.get("machine_id")
    if has_machine_id:
        if not isinstance(machine_id, str) or not machine_id.strip():
            return _structured_error(
                "invalid_machine_id",
                "machine_id 必须是非空字符串（未发任何 RPC）", 400,
                request_id=str(payload.get("request_id") or "") or None), 400
        machine_id = machine_id.strip()
        alias = ("instance_id" in payload or "capability" in payload
                 or "input" in payload)
        if alias:
            instance_id = str(payload.get("instance_id") or "").strip()
            capability = str(payload.get("capability") or "").strip()
            raw = payload.get("input", payload.get("action"))
            if not (instance_id and capability and isinstance(raw, dict)):
                return _structured_error(
                    "invalid_argument",
                    "machine action 需要 machine_id、instance_id、capability 和对象 input"
                    "（未发任何 RPC）", 400,
                    request_id=str(payload.get("request_id") or "") or None,
                    runtime=machine_id), 400
            if "targets" in payload:
                return _structured_error(
                    "invalid_argument",
                    "machine action 的 instance_id/capability 与 targets 不能同时给出"
                    "（未发任何 RPC）", 400,
                    request_id=str(payload.get("request_id") or "") or None,
                    runtime=machine_id), 400
            payload = {**payload,
                       "targets": [{"instance_id": instance_id,
                                    "capability": capability, "action": raw}]}
    if _operation_pin is not None:
        conflict = _pin_conflict(payload, _operation_pin)
        if conflict is not None:
            return conflict, int(conflict.get("status") or 409)
        connection = _connection_for_pin(_operation_pin)
        registered_target = None
        pin = dict(_operation_pin.get("pin") or {})
        target_public = None
    else:
        try:
            connection, registered_target, _target_source = (
                _resolve_operation_target(payload))
        except _RapError as exc:
            return _structured_error(exc.code, str(exc), exc.status), exc.status
        pin = _pin_payload(registered_target) if registered_target is not None else None
        target_public = (
            _public_target(registered_target) if registered_target is not None else None)
    try:
        targets = _targets(payload, connection)
    except _RapError as exc:
        return _structured_error(exc.code, str(exc), exc.status), exc.status
    if not targets:
        return _structured_error(
            "invalid_argument",
            "call 需要 targets=[{instance_id, capability, action}]（未发任何 RPC）",
            400, next="rap(op=\"describe\") 后按 capability/schema 构造 targets"), 400
    missing = [f"{t['instance_id']}.{t['capability']}" for t in targets if "action" not in t]
    if missing:
        return _structured_error(
            "invalid_argument",
            "call 的每个 target 都必须带 action：" + ", ".join(missing) + "（未发任何 RPC）",
            400), 400
    confirm = payload.get("confirm") is True
    dry_run = payload.get("dry_run") is True or not confirm
    request_id = str(payload.get("request_id") or "").strip() or uuid.uuid4().hex
    try:
        timeout_s = max(1.0, min(float(payload.get("timeout_s") or 120.0), 1800.0))
    except (TypeError, ValueError):
        return _structured_error("invalid_argument", "timeout_s 必须是数字", 400,
                                 request_id=request_id), 400

    # schema/plan summary —— 预览与执行都先算，Agent 才能看到自己发的是什么。
    try:
        _description, public, error = _describe_once(connection, timeout=5.0)
    except _RapError as exc:
        return _structured_error(
            exc.code, str(exc), exc.status, request_id=request_id,
            runtime=connection["id"]), exc.status
    if public is None:
        return _structured_error(
            "rap_unavailable", error or "Describe 失败，无法校验 targets", 502,
            request_id=request_id, runtime=connection["id"],
            next="rap(op=\"status\") 检查 runtime 健康后重试"), 502
    if _operation_pin is not None:
        expected_runtime = str((pin or {}).get("runtime_id") or "")
        if expected_runtime and _capability_source(public).get("runtime_id") != expected_runtime:
            return _structured_error(
                "runtime_identity_changed", "原执行端口的 runtime_id 已改变；未发送动作",
                409, request_id=request_id, runtime=connection["id"],
                dispatched=False), 409
        expected_bindings = {
            (row.get("instance_id"), row.get("capability")): row.get("binding_digest")
            for row in _operation_pin.get("bindings") or ()}
        current_bindings = {
            (row.get("instance_id"), row.get("capability")): row.get("binding_digest")
            for row in _capability_source(public).get("capabilities") or ()}
        for target in targets:
            key = (target["instance_id"], target["capability"])
            if expected_bindings.get(key) and expected_bindings[key] != current_bindings.get(key):
                return _structured_error(
                    "binding_changed", "原执行能力的 binding_digest 已改变；未发送动作",
                    409, request_id=request_id, runtime=connection["id"],
                    dispatched=False), 409
    rows = {(row["instance_id"], row["capability"]): row
            for row in _capability_rows(public)}
    problems: list[str] = []
    issues: list[dict] = []
    plan = []

    def add_issue(code: str, message: str, **extra) -> None:
        problems.append(message)
        issues.append({"code": code, "error": message, **extra})

    for target in targets:
        row = rows.get((target["instance_id"], target["capability"]))
        if row is None:
            add_issue(
                "capability_unavailable",
                f"{target['instance_id']}.{target['capability']} 不在该 runtime 的能力清单里",
                target={"instance_id": target["instance_id"],
                        "capability": target["capability"]})
            continue
        native_service_write = (row['kind']=='service' and row.get('access')=='write'
            and str(_capability_source(public).get('protocol_version',''))=='3')
        if row["kind"] == "service" and not native_service_write:
            add_issue(
                "unsupported_service_write",
                f"{row['key']} service 写不支持：需要 RAP V3 且显式声明 access=write",
                target={"instance_id": row["instance_id"],
                        "capability": row["capability"]})
            continue
        if row["kind"] == "action" and row.get("access") and row["access"] != "write":
            add_issue("not_writable", f"{row['key']} 未声明写访问（access={row['access']}）",
                      target={"instance_id": row["instance_id"], "capability": row["capability"]})
            continue
        if row["kind"] != "action" and not native_service_write:
            add_issue(
                "invalid_target", f"{row['key']} 的 kind={row['kind']}，不是可执行能力",
                target={"instance_id": row["instance_id"],
                        "capability": row["capability"]})
            continue
        ok, message = _schema_ok(row["input_schema"], target["action"])
        if not ok:
            add_issue("schema_validation_failed", f"{row['key']}: {message}",
                      target={"instance_id": row["instance_id"],
                              "capability": row["capability"]})
        plan.append({
            "instance_id": row["instance_id"],
            "capability": row["capability"],
            "profile": row["profile"],
            "verification": row["verification"],
            "action_keys": sorted(target["action"]) if isinstance(target["action"], dict) else None,
        })

    # Validate each capability's target set as one declared group.  Do this
    # after per-target lookup so an under-group is reported even when one arm's
    # schema alone is valid.
    by_capability: dict[str, list[str]] = {}
    for target in targets:
        by_capability.setdefault(target["capability"], []).append(target["instance_id"])
    for capability, instances in sorted(by_capability.items()):
        capability_rows = [row for (instance, cap), row in rows.items()
                           if cap == capability and instance in instances]
        if len(capability_rows) != len(set(instances)):
            continue  # unknown/duplicate targets already reported
        issue = _target_group_issue(capability, capability_rows, instances)
        if issue:
            add_issue(issue.pop("code"), issue.pop("error"), **issue)

    preview = {
        "ok": not problems,
        "op": "call",
        "preview": dry_run,
        "runtime": connection["id"],
        "request_id": request_id,
        "targets": plan,
        "executed": False,
        "dispatched": False,
        "outcome": "not_dispatched",
        "terminal": False,
        "requires_confirmation": bool(dry_run and not problems),
        "semantics_warning": (
            "预览只校验 RAP schema、能力归属与声明目标组，**不**证明可达性、"
            "碰撞余量、坐标系或夹爪单位正确；执行以 confirm=true 为准。"
            if dry_run else ""
        ),
        "problems": problems,
        "issues": issues,
        "next": (
            {"call": "rap(op=\"call\", params={...同上...\"confirm\": true})",
             "request_id": request_id} if dry_run and not problems else None
        ),
        "retry": False,
        **({"target": target_public, "pin": pin}
           if target_public is not None else {}),
    }
    if problems:
        preview["fix"] = ("按 issues[*].code 修正后重新预览；存在问题时不会下发，"
                          "也不提供 confirm next-step")
        # Preserve the most actionable group/schema facts at the top level too:
        # older clients read these fields directly, while new clients can still
        # walk issues[*] for the full list.
        for key in ("expected_groups", "target_group", "target"):
            value = issues[0].get(key)
            if value is not None:
                preview[key] = value
        if not dry_run:
            preview["code"] = issues[0]["code"]
            preview["error"] = problems[0]
        return preview, 200 if dry_run else 400
    if dry_run:
        return preview, 200
    live_episode_budget = (
        len(targets) == 1 and str(_capability_source(public).get("protocol_version")) == "3"
        and plan[0]["profile"] == _EPISODE_BUDGET_PROFILE
    )
    motion_owner = not live_episode_budget and any(
        target["capability"] not in _RAP_CONTROL_ONLY_CAPABILITIES for target in targets)
    if pin:
        _remember_operation_pin(pin, request_id=request_id)
    result, code = _execute_rap_call(
        connection, targets, request_id=request_id, timeout_s=timeout_s,
        preview=preview, actor=actor, motion_owner=motion_owner,
        target_pin=pin, **({"live_episode_budget": True} if live_episode_budget else {}))
    if pin and isinstance(result, dict):
        _remember_operation_pin(
            pin, action_id=str(result.get("action_id") or ""),
            request_id=str(result.get("request_id") or request_id))
        if target_public is not None:
            result.setdefault("target", target_public)
        result.setdefault("pin", pin)
        try:
            from domains import action_ops

            action_ops._journal(
                "execute",
                action_id=str(result.get("action_id") or ""),
                request_id=str(result.get("request_id") or request_id),
                runtime=str(connection.get("id") or ""),
                ok=bool(result.get("ok")),
                status=str(result.get("outcome") or ""),
                extra={"target_pin": pin})
        except Exception:  # noqa: BLE001 - audit is an enhancement
            pass
    return result, code


def _rap_register_payload(payload: dict) -> tuple[dict, int]:
    document = _registry_document()
    runtime = str(payload.get("runtime") or "").strip()
    if runtime:
        enabled = payload.get("enabled", True) is not False
        document["runtimes"][runtime] = bool(enabled)
    for key in ("enabled", "dynamic_tool_limit", "allow_profiles", "deny_capabilities"):
        if key in payload:
            document[key] = payload[key]
    document = _normalize_registry(document)
    document["updated_at_unix_ms"] = int(time.time() * 1000)
    _save_registry(document)
    return {"ok": True, "op": "register", **rap_registry_payload()}, 200


def _rap_unregister_payload(payload: dict) -> tuple[dict, int]:
    document = _registry_document()
    runtime = str(payload.get("runtime") or "").strip()
    if not runtime:
        raise _RapError("unregister 需要 runtime（System0 连接 id）")
    document["runtimes"][runtime] = False
    document["updated_at_unix_ms"] = int(time.time() * 1000)
    _save_registry(document)
    return {"ok": True, "op": "unregister", **rap_registry_payload()}, 200


def _rap_refresh_payload(payload: dict) -> tuple[dict, int]:
    """Re-Describe every runtime and report what changed since the last catalog."""
    previous = _CATALOG.get("value") or {}
    before = {
        (runtime["id"], row["key"])
        for runtime in previous.get("runtimes") or []
        for row in runtime.get("capabilities") or []
    }
    catalog = _catalog(force=True)
    after = {
        (runtime["id"], row["key"])
        for runtime in catalog["runtimes"]
        for row in runtime["capabilities"]
    }
    added = sorted(after - before)
    removed = sorted(before - after) if before else []
    return {
        "ok": True,
        "op": "refresh",
        "added": [{"runtime": r, "key": k} for r, k in added],
        "removed": [{"runtime": r, "key": k} for r, k in removed],
        "dynamic_tools": rap_dynamic_tools(registry=catalog["registry"]),
        "runtimes": catalog["runtimes"],
    }, 200


def rap_refresh_registry(payload: dict | None = None) -> tuple[dict, int]:
    """Public wrapper used by the aggregate read face / MCP on startup."""
    return _rap_refresh_payload(payload or {})


def _rap_dynamic_tools_payload(payload: dict) -> tuple[dict, int]:
    if payload:
        document = _registry_document()
        for key in ("enabled", "dynamic_tool_limit", "allow_profiles", "deny_capabilities"):
            if key in payload:
                document[key] = payload[key]
        document = _normalize_registry(document)
        document["updated_at_unix_ms"] = int(time.time() * 1000)
        _save_registry(document)
    return {"ok": True, "op": "dynamic_tools", **rap_dynamic_tools()}, 200


def canonical_rap_operation(operation) -> str:
    """The one operation normalization shared by dispatch and the profile guard.

    RAP accepts case/hyphen variants and a few historical aliases.  Authority
    checks must resolve exactly the same operation the dispatcher will execute.
    """
    op = str(operation or "").strip().lower().replace("-", "_")
    if op in {"dynamic_tools", "tools"}:
        return "dynamic_tools"
    if op in {"", "get", "list", "catalog"}:
        return "profiles"
    if op in {"register", "set"}:
        return "register"
    if op in {"unregister", "disable"}:
        return "unregister"
    if op in {"refresh", "reload"}:
        return "refresh"
    if op in {"action", "motion_action"}:
        return "action"
    return op


def control_rap_operation(operation, payload, *, actor: str = "",
                          confirm: bool = False,
                          _operation_pin: dict | None = None):
    """Dispatch one `domain=rap` operation; returns (payload, status)."""
    op = canonical_rap_operation(operation)
    body = dict(payload or {}) if isinstance(payload, dict) else {}
    if op == "dynamic_tools":
        return _rap_dynamic_tools_payload(body)
    if op == "registry":
        return rap_registry_payload(), 200
    if op == "profiles":
        return _rap_profiles_payload(body)
    if op == "describe":
        return _rap_describe_payload(body)
    if op == "status":
        return _rap_status_payload(body)
    if op == "state":
        return _read_frame_payload(body, observation=False)
    if op == "obs":
        return _read_frame_payload(body, observation=True)
    if op in {"action_status", "actionstate"}:
        # 零参数形态 = 查「当前动作槽被谁占着」（2026-10-27）。motion_action 的
        # action_status 走的就是这条 rap 域路径，所以兜底必须放在这里——
        # 只在 _motion_action_payload 里加分支是没有用的。
        if not (body.get("action_id") or body.get("request_id")):
            return _live_action_slot_payload(), 200
        return _action_status_payload(body)
    if op == "call":
        if body.get("confirm") is not True and confirm is True:
            body["confirm"] = True
        return _rap_call_payload(body, actor=actor, _operation_pin=_operation_pin)
    if op == "register":
        return _rap_register_payload(body)
    if op == "unregister":
        return _rap_unregister_payload(body)
    if op == "refresh":
        return _rap_refresh_payload(body)
    if op == "action":
        # motion_action：Agent 语义动作 → RAP targets（映射与可用性检查都在域内）。
        return _motion_action_payload(body, actor=actor)
    raise _RapError(
        f"rap 域不支持 operation={operation}（可用：{', '.join(RAP_OPERATIONS)}）",
        code="unsupported_operation",
    )


# ------------------------------------------------- RAP 原子动作映射 ---------
#
# 平台侧的 RAP 能力以 `Describe` 为准：动作名 → (RAP capability, action 模板)。
# 这里只做「Agent 语义 → RAP targets」的翻译；可用性、schema 校验、run 闸与
# audit 全部由 `domains/rap.py` 的 call 通道统一执行（与 rap(op="call") 同一实现）。
#
# 为什么要这层映射：robot_mcp 的 robot_return_home / robot_set_grippers 是它自己
# 的部署知识（桌面机型），搬到平台后必须由平台的 Describe 决定「有没有、怎么调」，
# 因此映射表只声明候选，缺能力时明确回 capability_unavailable 而不是盲发 RPC。
RAP_ACTION_TEMPLATES = {
    # High-level home/gripper plans are derived from the selected runtime's
    # Describe (groups + schema fields) by _home_plan/_plan_motion_targets.
    # Keeping empty templates here avoids reintroducing a transport timeout or
    # an arm name into a device action payload.
    "home": ("return_home", lambda params: {}),
    "grippers": ("set_gripper_position", lambda params: {}),
    "pause": (
        "set_action_paused",
        lambda params: {"action_id": str(params.get("action_id") or ""),
                        "paused": bool(params.get("paused", True))},
    ),
    "cancel": (
        "cancel_action",
        lambda params: {"action_id": str(params.get("action_id") or ""),
                        "request_id": str(params.get("request_id") or "")},
    ),
    "action_status": (
        "get_action_status",
        lambda params: {"action_id": str(params.get("action_id") or ""),
                        "request_id": str(params.get("request_id") or "")},
    ),
    "record_start": ("start_recording", lambda params: dict(params or {})),
    "record_stop": ("stop_recording", lambda params: dict(params or {})),
    "record_status": (
        "get_recording_status",
        lambda params: dict(params or {}),
    ),
}


def _describe_motion_rows(payload: dict, capability: str):
    """Return resolved-runtime action rows for one high-level capability.

    An existing action_id/request_id reuses its dispatch pin; a new operation
    resolves exactly once (explicit machine_id > explicit runtime > native
    default > legacy selected runtime).
    """
    action_id, request_id = _operation_identity(payload)
    try:
        record = _lookup_operation_pin(
            action_id=action_id, request_id=request_id, payload=payload)
    except _RapError as exc:
        return None, None, _structured_error(
            exc.code, str(exc), exc.status,
            need_explicit_runtime=(exc.code == "ambiguous_operation")), exc.status
    conflict = _pin_conflict(payload, record)
    if conflict is not None:
        return None, None, conflict, int(conflict.get("status") or 409)
    registered_target = None
    try:
        if record:
            connection = _connection_for_pin(record)
            connection = {
                **connection,
                "_machine_id": record.get("machine_id"),
                "_pin": dict(record.get("pin") or {}),
                "_operation_pin": record,
            }
        elif action_id or request_id:
            # Identity without a pin: legacy keeps its historical selected-runtime
            # lookup; native mode must not redirect to the next selection.
            try:
                native_id = _native_default_machine_id()
            except _RapError as exc:
                return None, None, _structured_error(
                    exc.code, str(exc), exc.status), exc.status
            if native_id:
                return None, None, _structured_error(
                    "unknown_operation",
                    "未找到该 operation 的原始目标 pin；不会把查询/取消重定向到下一选择",
                    404, request_id=request_id or action_id), 404
            connection = _legacy_existing_connection(payload)
        else:
            connection, registered_target, _source = _resolve_operation_target(payload)
            if registered_target is not None:
                connection = {
                    **connection,
                    "_machine_id": registered_target.machine_id,
                    "_pin": _pin_payload(registered_target),
                }
    except _RapError as exc:
        return None, None, _structured_error(exc.code, str(exc), exc.status), exc.status
    try:
        if registered_target is not None:
            public = _capability_source(dict(
                (registered_target.profile or {}).get("descriptor") or {}))
            error = None
        else:
            _description, public, error = _describe_once(connection, timeout=5.0)
    except _RapError as exc:
        return None, None, _structured_error(
            exc.code, str(exc), exc.status,
            runtime=connection["id"]), exc.status
    if public is None:
        return None, None, _structured_error(
            "rap_unavailable", error or "Describe 失败", 502,
            runtime=connection["id"], request_id=str(payload.get("request_id") or "")), 502
    rows = [row for row in _capability_rows(public)
            if row["capability"] == capability and row["kind"] == "action"]
    if not rows:
        return connection, None, _structured_error(
            "capability_unavailable",
            f"当前所选 RAP runtime 没有声明 {capability} 能力（未发任何 RPC）",
            409, runtime=connection["id"],
            request_id=str(payload.get("request_id") or ""),
            next="rap(op=\"profiles\") 查看这台设备真正提供的能力"), 409
    return connection, rows, None, 200


def _plan_motion_targets(payload: dict, capability: str, action_body: dict,
                         *, runtime: str = "") -> tuple[dict | None, dict | None, int]:
    """Plan targets for a high-level capability from selected-runtime Describe."""
    connection, rows, error, status = _describe_motion_rows(payload, capability)
    if error is not None:
        return None, error, status
    assert rows is not None and connection is not None
    group = _group_for_motion(rows)
    by_instance = {row["instance_id"]: row for row in rows}
    missing = [instance for instance in group if instance not in by_instance]
    if missing:
        return None, _structured_error(
            "invalid_target_group",
            f"{capability} 声明的目标组包含未声明实例：{missing}（未发任何 RPC）",
            409, runtime=connection["id"],
            request_id=str(payload.get("request_id") or ""),
            expected_group=group), 409
    request_id = str(payload.get("request_id") or "").strip() or uuid.uuid4().hex
    targets = [{"instance_id": instance, "capability": capability,
                "action": dict(action_body)} for instance in group]
    return {
        "ok": True,
        "runtime": runtime or connection["id"],
        "request_id": request_id,
        "target_group": list(group),
        "targets": targets,
        "action": dict(action_body),
        "executed": False,
        "dispatched": False,
        "outcome": "not_dispatched",
        **({"machine_id": connection["_machine_id"],
            "pin": dict(connection.get("_pin") or {})}
           if connection.get("_machine_id") else {}),
    }, None, 200


def _gripper_side(row: dict, instance_id: str) -> str:
    """Resolve left/right or return empty (never guess a gripper side)."""
    semantics = row.get("semantics") or {}
    side = str(semantics.get("side") or "").strip().lower()
    if side in {"left", "right"}:
        return side
    token = str(instance_id or "").rsplit("_", 1)[-1].lower()
    return token if token in {"left", "right"} else ""


def _gripper_action_body(rows: list[dict], params: dict) -> dict:
    """Build gripper fields only when the capability schema declares them."""
    properties: dict = {}
    for row in rows:
        properties.update(_schema_properties(row))
    body: dict = {}
    if "position" in properties:
        body["position"] = None  # split per side by the caller
    if "duration_s" in properties:
        try:
            body["duration_s"] = float(params.get("duration_s") or 1.0)
        except (TypeError, ValueError):
            raise _RapError("duration_s 必须是数字", code="invalid_argument")
    return body


def _motion_action_payload(payload: dict, *, actor: str = "") -> tuple[dict, int]:
    """Turn one ``motion_action`` request into a RAP (or platform) operation.

    ``RAP_ACTION_TEMPLATES`` 的动作走 RAP 通用 call：先按当前 runtime 的能力清单
    判定「有没有这项能力」，有才拼 targets；没有就回 ``capability_unavailable``
    且**不发任何 RPC**（与 robot_mcp 的「先查 descriptor 再调用」同一纪律）。
    ``set_trajectory_targets`` 直接透传 Agent 自己的 RAP targets。
    """
    action = str(payload.get("action") or "").strip().lower().replace("-", "_")
    # robot_mcp / 人类口语里的别名统一到本域的动作名（只做同义归一，不变语义）。
    action = {
        "set_grippers": "grippers",
        "set_gripper_position": "grippers",
        "return_home": "home",
        "gripper_zero": "calibrate_gripper_zero",
        "safe_stop": "stop",
        "cancel_action": "cancel",
        "get_action_status": "action_status",
        "start_recording": "record_start",
        "stop_recording": "record_stop",
        "get_recording_status": "record_status",
    }.get(action, action)
    params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
    confirm = payload.get("confirm") is True
    dry_run = payload.get("dry_run") is True
    operation = str(payload.get("operation") or "").strip().lower()

    # 安全停：平台自己的 stop 通道（免确认、不被租约阻塞）。
    if action == "stop":
        # _stop_payload 只回载荷（无状态码）；与 run 域 stop 用同一条安全通道。
        # wait_s>0 uses one bounded scoped gateway stop and only acknowledges
        # the gateway's own confirmed proof; engine_stopped is not proof.
        reason = str(params.get("reason") or "motion_action.stop")
        try:
            wait_s = float(params.get("wait_s") or 0)
        except (TypeError, ValueError):
            wait_s = 0.0
        if wait_s > 0:
            return _srv()._stop_payload(reason, wait_s=wait_s), 200
        return _srv()._stop_payload(reason), 200
    if action in {"gripper_baseline", "capture_gripper_baseline"}:
        # 空载基线（抓取判定用）：只读当前位姿，不动机器人。要求机器人在静稳状态
        # （爪全开/未夹物）时调用——夹着东西采基线会让后续判定全错。
        import grasp_contact as _grasp
        result = _grasp.capture_baseline()
        return {"ok": bool(result.get("ok")), **result}, (200 if result.get("ok") else 503)
    if action in {"calibrate_gripper_zero", "gripper_zero"}:
        # params.system0 指定机器（2026-10-27：这是每台 RAP 机自己的能力）。
        zero_target = str(params.get("system0") or "").strip() or None
        return _srv()._gripper_zero_calibrate_payload(zero_target) if confirm else (
            {"ok": False, "code": "confirmation_required",
             "error": "抓夹零点校准会让双侧夹爪压上硬止点（爪内不得有物体）；请显式传 confirm=true"},
            400,
        )
    if action in {"joint_zero", "joint_home"}:
        if not confirm:
            return {"ok": False, "code": "confirmation_required",
                    "error": "关节归零会驱动双臂回零位；请显式传 confirm=true"}, 400
        return _srv()._joint_zero_payload(operation or "start")

    # 其余动作：RAP 统一通道。
    body = dict(params)
    if action == "set_trajectory_targets":
        runtime = str(payload.get("runtime") or params.get("runtime") or "").strip()
        targets = params.get("targets")
        if not isinstance(targets, list) or not targets:
            return {"ok": False, "code": "invalid_request",
                    "error": "set_trajectory_targets 需要 params.targets=[{instance_id, capability, action}]"}, 400
        call_payload = {"targets": targets, "confirm": confirm, "dry_run": dry_run or not confirm}
        if runtime:
            call_payload["runtime"] = runtime
        if params.get("request_id"):
            call_payload["request_id"] = params["request_id"]
        if params.get("timeout_s"):
            call_payload["timeout_s"] = params["timeout_s"]
        return control_rap_operation("call", call_payload, actor=actor, confirm=confirm)

    # action_status 无 action_id 时返回「当前动作槽/任务槽被谁占着」的现场（2026-10-27）。
    # 原来它硬性要求 action_id，于是"现在有没有动作在飞"这个最基本的查询只能
    # 从 platform_read(sections="actions") 的直驱台账里反推——而那份台账是
    # 历史流水（10KB），不是当前槽位。这里给一条零参数查询，不发任何 RPC。
    if action == "action_status":
        if not (params.get("action_id") or params.get("request_id")):
            return _live_action_slot_payload(), 200
        # With an identity this is a read-only State.GetStatus query, not a
        # synthetic RAP action capability.  Do not require get_action_status to
        # appear in Describe (most runtimes do not declare it).
        query = dict(payload)
        query.update({key: params[key] for key in
                      ("action_id", "request_id", "machine_id", "runtime",
                       "connection", "timeout_s")
                      if params.get(key) not in (None, "")})
        return _action_status_payload(query)

    if action == "home":
        # High-level home: plan exactly the selected runtime's declared group and
        # only schema-declared fields.  Preview is pure Describe; confirm routes
        # the same targets through the canonical call path (run gate + scoped
        # gateway owner + stop identity), never a second home implementation.
        plan, error, status = _home_plan(payload)
        if error is not None:
            return error, status
        assert plan is not None
        if dry_run or not confirm:
            plan["dry_run"] = True
            plan["next"] = {
                "call": "motion_action(action=\"home\", confirm=true)",
                "request_id": plan["request_id"],
            }
            return plan, 200
        call_payload = {
            "targets": [{"instance_id": target["instance_id"],
                         "capability": target["capability"],
                         "action": target["action"]}
                        for target in plan["targets"]],
            "request_id": plan["request_id"],
            "timeout_s": plan["transport_timeout_s"],
            "confirm": True,
            "dry_run": False,
        }
        if plan.get("machine_id"):
            call_payload["machine_id"] = plan["machine_id"]
        else:
            call_payload["runtime"] = plan["runtime"]
        result, code = control_rap_operation("call", call_payload, actor=actor,
                                             confirm=True)
        if isinstance(result, dict):
            result.setdefault("target_group", plan["target_group"])
            result.setdefault("transport_timeout_s", plan["transport_timeout_s"])
            result.setdefault("planned_targets", [
                {"instance_id": target["instance_id"],
                 "capability": target["capability"],
                 "action": dict(target["action"])}
                for target in plan["targets"]
            ])
        return result, code

    template = RAP_ACTION_TEMPLATES.get(action)
    if template is None:
        return _structured_error(
            "unsupported_action",
            f"motion_action 不支持 {action}（可用："
            + ", ".join(sorted([*RAP_ACTION_TEMPLATES, "stop",
                                "calibrate_gripper_zero", "joint_zero",
                                "set_trajectory_targets"])) + "）",
            400, request_id=str(payload.get("request_id") or "")), 400
    capability, build_action = template
    if action in {"cancel", "pause"}:
        # Cancel/pause carry their identity in params; lift it so the existing
        # dispatch pin can be reused instead of the next global selection.
        payload = {**payload,
                   **({"action_id": params["action_id"]}
                      if params.get("action_id") else {}),
                   **({"request_id": params["request_id"]}
                      if params.get("request_id") else {}),
                   **({"machine_id": params["machine_id"]}
                      if params.get("machine_id") else {})}
    connection, rows, error, status = _describe_motion_rows(payload, capability)
    if error is not None:
        return error, status
    assert rows is not None and connection is not None
    if action in {"cancel", "action_status", "pause"} and not params.get("action_id"):
        return _structured_error(
            "invalid_argument", f"{action} 需要 params.action_id", 400,
            request_id=str(payload.get("request_id") or "")), 400
    action_body = build_action(params)
    if capability == "set_gripper_position":
        try:
            gripper_body = _gripper_action_body(rows, params)
        except _RapError as exc:
            return _structured_error(
                exc.code, str(exc), exc.status,
                request_id=str(payload.get("request_id") or "")), exc.status
        group = _group_for_motion(rows)
        by_instance = {row["instance_id"]: row for row in rows}
        missing = [instance for instance in group if instance not in by_instance]
        if missing:
            return _structured_error(
                "invalid_target_group",
                f"set_gripper_position 声明的目标组包含未声明实例：{missing}（未发任何 RPC）",
                409, runtime=connection["id"], expected_group=group,
                request_id=str(payload.get("request_id") or "")), 409
        # "grippers" is a plural command.  A runtime that only declares
        # per-gripper singleton groups must not be silently half-driven; keep
        # singleton control on the explicit raw/capability path instead.
        if len(by_instance) > 1 and set(group) != set(by_instance):
            return _structured_error(
                "invalid_target_group",
                ("grippers 是双侧复数命令，但该 runtime 声明的目标组只覆盖 "
                 f"{sorted(group)}（全部实例：{sorted(by_instance)}）；"
                 "若要单侧控制请显式用 rap(op=\"call\") 或 "
                 "motion_action(action=\"set_trajectory_targets\")，未发任何 RPC"),
                409, runtime=connection["id"], target_group=list(group),
                expected_groups=[sorted(by_instance)],
                request_id=str(payload.get("request_id") or "")), 409
        targets = []
        for instance in group:
            row = by_instance[instance]
            action = dict(gripper_body)
            if "position" in action:
                side = _gripper_side(row, instance)
                if side not in {"left", "right"}:
                    return _structured_error(
                        "ambiguous_gripper_side",
                        (f"无法从 instance_id={instance!r}/semantics 判断夹爪左右侧；"
                         "拒绝把位置套到任意一侧（未发任何 RPC）"),
                        400, runtime=connection["id"],
                        target_group=list(group),
                        request_id=str(payload.get("request_id") or "")), 400
                try:
                    action["position"] = float(params.get(side, 0.0))
                except (TypeError, ValueError):
                    return _structured_error(
                        "invalid_argument", f"{side} 夹爪位置必须是数字", 400,
                        request_id=str(payload.get("request_id") or "")), 400
            targets.append({"instance_id": instance, "capability": capability,
                            "action": action})
        plan = {
            "ok": True,
            "runtime": connection["id"],
            "request_id": str(payload.get("request_id") or "").strip() or uuid.uuid4().hex,
            "target_group": list(group),
            "targets": targets,
            "action": dict(gripper_body),
            "executed": False,
            "dispatched": False,
            "outcome": "not_dispatched",
        }
    elif action in {"pause", "cancel", "action_status", "record_start",
                    "record_stop", "record_status"}:
        group = _group_for_motion(rows)
        by_instance = {row["instance_id"]: row for row in rows}
        targets = [{"instance_id": instance, "capability": capability,
                    "action": dict(action_body)}
                   for instance in group if instance in by_instance]
        plan = {
            "ok": True,
            "runtime": connection["id"],
            "request_id": str(payload.get("request_id") or "").strip() or uuid.uuid4().hex,
            "target_group": list(group),
            "targets": targets,
            "action": dict(action_body),
            "executed": False,
            "dispatched": False,
            "outcome": "not_dispatched",
        }
    else:
        plan, error, status = _plan_motion_targets(
            payload, capability, action_body, runtime=connection["id"])
        if error is not None:
            return error, status
        assert plan is not None
    if connection.get("_machine_id"):
        plan.setdefault("machine_id", connection["_machine_id"])
        plan.setdefault("pin", dict(connection.get("_pin") or {}))
    call_payload = {
        "targets": plan["targets"],
        "confirm": bool(confirm and not dry_run),
        "dry_run": bool(dry_run or not confirm),
        "runtime": plan.get("runtime") or connection["id"],
        "request_id": plan.get("request_id"),
    }
    if plan.get("machine_id"):
        call_payload["machine_id"] = plan["machine_id"]
    if params.get("timeout_s"):
        call_payload["timeout_s"] = params["timeout_s"]
    result, code = control_rap_operation(
        "call", call_payload, actor=actor,
        confirm=call_payload["confirm"],
        _operation_pin=connection.get("_operation_pin"))
    if isinstance(result, dict):
        result.setdefault("target_group", plan.get("target_group"))
        result.setdefault("planned_targets", plan.get("targets"))
    return result, code
