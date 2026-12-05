#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Trusted MCP toolset provider shared by both production MCP entries.

The platform has two normal MCP entries:

* ``agent_mcp.rpc`` serves ``POST /mcp`` on the platform port;
* ``platform_mcp.build_mcp`` serves the standalone stdio / streamable-HTTP
  adapter.

They keep their existing wire surface.  This module only adds one carefully
bounded extension point: a profile-selected, trusted ``mcp-toolset`` candidate
whose tools are advertised and called through the same provider in both
entries.  It is deliberately *not* a second MCP server, a device handle, a
lease/actor API, or a dynamic installer.

Selection
---------
The only selection input is the existing unified extension document
``CEREBELLUM_EXTENSION_PROFILE`` (schema 1).  No new environment variable is
introduced.  Production entries consume the *one* boot-built
:class:`plugins.extensions.ExtensionRegistry`: its ``selected("mcp-toolset")``
specs are the authority for ``tools/list`` and ``tools/call`` in both entries
and for the standalone build.  The registry owns profile parsing, candidate
discovery and fail-closed duplicate/disabled/mismatched handling.  When a
process cannot share that object (the standalone adapter), it calls the same
``build_registry`` builder exactly once and derives the same lookup; nothing
re-parses the profile per request.  A ``kind=mcp-toolset`` entry resolves to a
trusted, in-process descriptor from :func:`candidate_catalog`.

Candidates
----------
The built-in ``sample.readonly`` descriptor stays in this module so a minimal
standalone image (no ``plugins/`` package) keeps its historical behaviour.
Additional trusted descriptors are shipped *inside the plugin package* under
``plugins/mcp_toolsets/_contrib/``; that package owns an explicit Python
allowlist and imports exactly the modules it names.  A manifest remains
data-only: it can select an installed id, never a module/path/code.  Missing or
broken plugin contributions are diagnostics, never a startup failure, and never
hide the built-in sample.

Naming
------
A toolset tool is always ``toolset_<namespace>_<action>`` where
``<namespace>`` is derived from the toolset id.  The prefix cannot collide
with the five compact wire names, ``CORE_TOOL_SPECS`` aliases, robot
``toolset_health``, ``xr.*`` or device-derived ``rap_*`` names.  Descriptors
whose tools violate the rule are skipped; they never reach ``tools/list``.

Safety
------
Handlers receive only a JSON arguments object and return data.  They are not
given a platform client, device handle, write API, lease, actor or token.
Identity/runtime fields are rejected through the same guard the frozen
profiles use.  JSON Schema validation reuses ``agent_mcp._argument_error``.
A timeout or exception is returned for that one call; it cannot break the
other toolset tools or the core wire surface.  Worker concurrency is bounded per
tool (a timed-out worker keeps its slot until it really exits), and a handler
failure is returned as one fixed, non-sensitive error.  A frozen Agent manifest
remains authoritative: it lists exactly its own specs, and even a manifest that
mentioned a toolset name would not enable this provider.
"""
from __future__ import annotations

import json
import os
import queue
import re
import sys
import threading
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Mapping

import mcp_wire

__all__ = [
    "KIND",
    "PROTOCOL",
    "PROFILE_ENV",
    "TOOL_PREFIX",
    "ToolSpec",
    "ToolsetDescriptor",
    "ToolsetError",
    "ToolsetCatalog",
    "ToolsetProvider",
    "candidate_catalog",
    "profile_lookup",
    "lookup_from_extension_registry",
    "registry_lookup",
    "register_candidates",
    "provider",
    "startup_lookup",
    "report_diagnostics",
    "DEFAULT_MAX_INFLIGHT_PER_TOOL",
    "MAX_INFLIGHT_PER_TOOL",
    "enabled_specs",
    "is_toolset_name",
]

KIND = "mcp-toolset"
PROTOCOL = "mcp-toolset-v1"
#: Reuse the unified extension profile; this module must not invent another env.
PROFILE_ENV = "CEREBELLUM_EXTENSION_PROFILE"
PROFILE_SCHEMA = 1
MAX_PROFILE_BYTES = 64 * 1024
MAX_EXTENSIONS = 32

TOOL_PREFIX = "toolset_"
#: A stuck handler must not accumulate unbounded daemon threads.  The limit is
#: per tool, so one bad tool cannot starve its siblings; a timed-out worker keeps
#: its slot until its handler actually returns.
DEFAULT_MAX_INFLIGHT_PER_TOOL = 2
#: Backwards/operator-friendly spelling of the same bound.
#: Compatibility export retained from MCP upstream 961da648.
MAX_INFLIGHT_PER_TOOL = DEFAULT_MAX_INFLIGHT_PER_TOOL
DIAGNOSTIC_MAX_CHARS = 300
_ENTRY_KEYS = frozenset({"kind", "id", "enabled", "protocol", "version"})
_ID_RE = re.compile(r"^[a-z][a-z0-9]*(?:[.-][a-z0-9]+)*$")
_TOOL_RE = re.compile(r"^toolset_[a-z0-9]+(?:_[a-z0-9]+)+$")
#: Identity/runtime spoofing fields are rejected by the same policy as frozen
#: Agent tool profiles.  Keep this local fallback for a standalone adapter that
#: cannot import the platform policy module.
_IDENTITY_KEYS = frozenset({
    "actor", "owner", "lock_token", "runtime", "runtime_id",
    "endpoint", "motion_addr",
})
_CEREBELLUM_ROOT = Path(__file__).resolve().parents[1]

#: Diagnostics are operator-facing stderr lines.  They are deduplicated and
#: bounded so a malformed profile cannot flood a long-running server, and this
#: path never returns exception text to an MCP client.
_REPORTED_DIAGNOSTICS: set[str] = set()
_REPORT_LOCK = threading.Lock()


def _bounded_diagnostic(value: Any) -> str:
    text = " ".join(str(value or "").replace("\x00", " ").split())
    if len(text) > DIAGNOSTIC_MAX_CHARS:
        text = text[:DIAGNOSTIC_MAX_CHARS - 3] + "..."
    return text


_CONTRIBUTION_DIAGNOSTIC_RE = re.compile(
    r"contribution (?:import|factory) failed "
    r"\([A-Za-z_][A-Za-z0-9_]{0,63}\)")


def _contribution_diagnostic(value: Any) -> str:
    """Keep only the fixed category from a plugin contribution diagnostic.

    The plugin loader already emits category-only text.  This host-side check
    is defence in depth: a future/broken contribution must not be able to leak
    a path or original exception text into the extension inventory.
    """
    text = _bounded_diagnostic(value)
    if _CONTRIBUTION_DIAGNOSTIC_RE.fullmatch(text):
        return text
    return "contribution unavailable (redacted)"


def report_diagnostics(diagnostics) -> tuple[str, ...]:
    """Print new toolset diagnostics once to stderr; return the fresh lines.

    Both production entries call this after building their provider.  The
    central integration may also call :func:`startup_lookup`, which reports the
    profile diagnostics at boot.  Deduplication is process-wide so a request
    loop cannot repeat the same warning on every tools/call.
    """
    fresh: list[str] = []
    with _REPORT_LOCK:
        for item in diagnostics or ():
            text = _bounded_diagnostic(item)
            if not text or text in _REPORTED_DIAGNOSTICS:
                continue
            _REPORTED_DIAGNOSTICS.add(text)
            fresh.append(text)
    for text in fresh:
        print(f"[mcp-toolsets] {text}", file=sys.stderr, flush=True)
    return tuple(fresh)

#: The production sample is harmless data and is disabled by default.  Enabling
#: it only changes tools/list when the unified profile explicitly selects it.
SAMPLE_ID = "sample.readonly"
SAMPLE_DESCRIBE = "toolset_sample_readonly_describe"
SAMPLE_ECHO = "toolset_sample_readonly_echo"


class ToolsetError(ValueError):
    """A candidate or selected descriptor that must not be exposed."""


class _ToolsetTimeout(RuntimeError):
    pass


class _ToolsetBusy(RuntimeError):
    pass


@dataclass(frozen=True)
class ToolSpec:
    """One advertised tool and its pure-data handler."""

    name: str
    description: str
    inputSchema: dict
    handler: Callable[[dict], Any] = field(repr=False, compare=False)


@dataclass(frozen=True)
class ToolsetDescriptor:
    """A trusted descriptor; ``target`` contents never come from the profile."""

    id: str
    version: str
    protocol: str
    enabled: bool
    tools: tuple[ToolSpec, ...]
    source: str = "candidate"

    def public(self) -> dict:
        return {
            "kind": KIND, "id": self.id, "version": self.version,
            "protocol": self.protocol, "enabled": bool(self.enabled),
            "source": self.source,
            "tools": [tool.name for tool in self.tools],
        }


def _namespace(extension_id: str) -> str:
    return TOOL_PREFIX + re.sub(r"[^a-z0-9]+", "_", extension_id).strip("_") + "_"


def _check_id(extension_id: str) -> str:
    value = str(extension_id or "").strip()
    if not value or len(value) > 64 or not _ID_RE.match(value):
        raise ToolsetError(f"unsafe mcp-toolset id {extension_id!r}")
    return value


def _check_version(version: str) -> str:
    value = str(version or "").strip()
    if not value or len(value) > 32:
        raise ToolsetError("mcp-toolset version is missing or too long")
    return value


def _check_protocol(protocol: str) -> str:
    if str(protocol or "").strip() != PROTOCOL:
        raise ToolsetError(
            f"incompatible protocol {protocol!r}; expected {PROTOCOL!r}")
    return PROTOCOL


def _check_tool_name(extension_id: str, name: str) -> str:
    value = str(name or "").strip()
    if not _TOOL_RE.match(value):
        raise ToolsetError(
            f"tool name {name!r} must be {TOOL_PREFIX}<namespace>_<action>; "
            "names without a toolset namespace are reserved")
    namespace = _namespace(extension_id)
    if not value.startswith(namespace) or value == namespace:
        raise ToolsetError(
            f"tool name {name!r} is outside toolset {extension_id!r} namespace")
    # Defensive: even with the prefix rule, never let a future descriptor reuse
    # a canonical wire name, a hidden alias, or a device-derived namespace.
    if value in set(mcp_wire.WIRE_TOOL_NAMES) or value.startswith(("rap_", "xr.")):
        raise ToolsetError(f"tool name {name!r} is reserved by the platform")
    return value


def _check_schema(schema: Any) -> dict:
    if not isinstance(schema, dict):
        raise ToolsetError("tool inputSchema must be an object")
    if schema.get("type", "object") != "object":
        raise ToolsetError("tool inputSchema type must be object")
    return json.loads(json.dumps(schema))


def _validate_tools(descriptor: ToolsetDescriptor,
                    diagnostics: list[str] | None = None) -> tuple[ToolSpec, ...]:
    """Validate tools independently; one bad tool must not hide the others."""
    kept: list[ToolSpec] = []
    seen: set[str] = set()
    for tool in descriptor.tools:
        try:
            name = _check_tool_name(descriptor.id, tool.name)
            if name in seen:
                raise ToolsetError(f"duplicate tool name {name!r}")
            if not callable(tool.handler):
                raise ToolsetError(f"tool {name!r} has no trusted handler")
            schema = _check_schema(tool.inputSchema)
        except ToolsetError as exc:
            if diagnostics is not None:
                diagnostics.append(
                    f"{KIND}/{descriptor.id}: {exc}")
            continue
        seen.add(name)
        kept.append(ToolSpec(name=name, description=str(tool.description or ""),
                             inputSchema=schema, handler=tool.handler))
    return tuple(kept)


def _normalize_descriptor(descriptor: ToolsetDescriptor,
                          diagnostics: list[str]) -> ToolsetDescriptor | None:
    try:
        extension_id = _check_id(descriptor.id)
        version = _check_version(descriptor.version)
        protocol = _check_protocol(descriptor.protocol)
    except ToolsetError as exc:
        diagnostics.append(f"{KIND}/{descriptor.id or '?'}: {exc}")
        return None
    tools = _validate_tools(replace(descriptor, id=extension_id), diagnostics)
    if not tools:
        diagnostics.append(f"{KIND}/{extension_id}: no valid tools")
        return None
    return replace(descriptor, id=extension_id, version=version,
                   protocol=protocol, tools=tools)


class ToolsetCatalog:
    """Small in-process candidate catalog with duplicate rejection."""

    def __init__(self):
        self._items: dict[str, ToolsetDescriptor] = {}
        self._names: dict[str, str] = {}
        self.diagnostics: list[str] = []

    def add(self, descriptor: ToolsetDescriptor) -> ToolsetDescriptor:
        normalized = _normalize_descriptor(descriptor, self.diagnostics)
        if normalized is None:
            raise ToolsetError(f"invalid mcp-toolset {descriptor.id!r}")
        if normalized.id in self._items:
            raise ToolsetError(f"duplicate mcp-toolset id {normalized.id!r}")
        for tool in normalized.tools:
            owner = self._names.get(tool.name)
            if owner is not None:
                raise ToolsetError(
                    f"duplicate mcp-toolset tool {tool.name!r} "
                    f"({owner} and {normalized.id})")
        self._items[normalized.id] = normalized
        for tool in normalized.tools:
            self._names[tool.name] = normalized.id
        return normalized

    def descriptors(self) -> tuple[ToolsetDescriptor, ...]:
        return tuple(self._items[key] for key in sorted(self._items))

    def by_id(self, extension_id: str) -> ToolsetDescriptor | None:
        return self._items.get(str(extension_id or "").casefold())

    def names(self) -> frozenset[str]:
        return frozenset(self._names)


def _sample_describe(arguments: dict) -> dict:
    return {
        "ok": True,
        "kind": KIND,
        "toolset": SAMPLE_ID,
        "version": "1.0.0",
        "read_only": True,
        "source": "pure-data",
        "capabilities": ["describe", "echo"],
        "note": "生产入口的只读样板；不持有设备句柄、写 API、租约或 actor。",
    }


def _sample_echo(arguments: dict) -> dict:
    return {
        "ok": True,
        "kind": KIND,
        "toolset": SAMPLE_ID,
        "read_only": True,
        "message": str(arguments.get("message") or ""),
    }


def _sample_descriptor() -> ToolsetDescriptor:
    return ToolsetDescriptor(
        id=SAMPLE_ID,
        version="1.0.0",
        protocol=PROTOCOL,
        enabled=False,
        source="candidate",
        tools=(
            ToolSpec(
                name=SAMPLE_DESCRIBE,
                description=(
                    "只读样板工具集：返回自身元数据。无参数、无设备访问、无写操作；"
                    "仅在统一扩展 profile 显式选择 sample.readonly 时出现。"),
                inputSchema={
                    "type": "object", "properties": {},
                    "additionalProperties": False,
                },
                handler=_sample_describe,
            ),
            ToolSpec(
                name=SAMPLE_ECHO,
                description=(
                    "只读样板工具集：原样返回 message，用于验证 schema 校验与调用"
                    "链路。不读取设备、不写平台状态。"),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "message": {"type": "string", "maxLength": 200},
                    },
                    "additionalProperties": False,
                },
                handler=_sample_echo,
            ),
        ),
    )


def _plugin_contributions():
    """Load descriptors from the optional plugin package's static allowlist.

    The host imports one fixed package module only.  That package owns its
    explicit loader list; no manifest field can influence the import.  A truly
    absent optional plugin package stays silent so a standalone/minimal image
    keeps the historical sample-only surface.  A broken installed package or
    contribution is reported as a redacted category only (never a path or the
    original exception text) and is not a startup failure, so the built-in
    sample and the core MCP wire keep working.
    """
    try:
        root = str(_CEREBELLUM_ROOT)
        if root not in sys.path:
            sys.path.insert(0, root)
        from plugins.mcp_toolsets import load_descriptors  # type: ignore
    except ModuleNotFoundError as exc:
        # The plugin root (or this optional package) is not installed.  That is
        # the historical minimal-image case, not a broken installed
        # contribution, so it stays noise-free.
        if str(getattr(exc, "name", "") or "") in (
                "plugins", "plugins.mcp_toolsets"):
            return (), ()
        return (), (
            f"{KIND}: trusted plugin contributions unavailable: "
            "ModuleNotFoundError",
        )
    except Exception as exc:  # noqa: BLE001 - plugin package is optional
        return (), (
            f"{KIND}: trusted plugin contributions unavailable: "
            f"{type(exc).__name__}",
        )
    try:
        descriptors, diagnostics = load_descriptors(sys.modules[__name__])
    except Exception as exc:  # noqa: BLE001 - one package failure only
        return (), (
            f"{KIND}: trusted plugin contributions failed: "
            f"{type(exc).__name__}",
        )
    return (tuple(descriptors or ()),
            tuple(f"{KIND}: {_contribution_diagnostic(item)}"
                  for item in (diagnostics or ())))


def candidate_catalog() -> ToolsetCatalog:
    """The reviewable candidate set; all candidates are off unless selected."""
    catalog = ToolsetCatalog()
    catalog.add(_sample_descriptor())
    descriptors, diagnostics = _plugin_contributions()
    catalog.diagnostics.extend(diagnostics)
    for descriptor in descriptors:
        try:
            catalog.add(descriptor)
        except Exception as exc:  # noqa: BLE001 - one candidate only
            # A ToolsetError carries a precise validation message; any other
            # hostile/broken object is reduced to its type.  The built-in
            # sample has already been added and stays available.
            detail = (str(exc) if isinstance(exc, ToolsetError)
                      else type(exc).__name__)
            try:
                label = str(getattr(descriptor, "id", "?"))
            except Exception:  # noqa: BLE001 - hostile id property
                label = type(descriptor).__name__
            message = f"{KIND}/{label}: {detail}"
            if message not in catalog.diagnostics:
                catalog.diagnostics.append(message)
    return catalog


def _load_profile_document(raw: str) -> dict:
    """Parse the unified document, reusing plugins.extensions when available."""
    try:
        root = str(_CEREBELLUM_ROOT)
        if root not in sys.path:
            sys.path.insert(0, root)
        from plugins.extensions import _load_unified_document  # type: ignore
    except Exception:  # noqa: BLE001 - standalone adapter need not ship plugins
        _load_unified_document = None
    if _load_unified_document is not None:
        return _load_unified_document(raw)
    # Dependency-light fallback with the same source-of-truth format.  This is
    # not a second profile language: inline JSON or a path to the same schema.
    value = str(raw or "").strip()
    if not value:
        raise ToolsetError("extension profile is empty")
    if value.startswith("{"):
        try:
            data = json.loads(value)
        except ValueError as exc:
            raise ToolsetError(f"extension profile is not valid JSON: {exc}") from exc
    else:
        path = Path(value).expanduser()
        if not path.is_absolute():
            path = _CEREBELLUM_ROOT / path
        try:
            size = path.resolve().stat().st_size
        except OSError as exc:
            raise ToolsetError(f"extension profile is not readable: {exc}") from exc
        if size <= 0 or size > MAX_PROFILE_BYTES:
            raise ToolsetError(f"extension profile size {size} is invalid")
        try:
            data = json.loads(path.resolve().read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError) as exc:
            raise ToolsetError(f"extension profile is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ToolsetError("extension profile top level must be an object")
    return data


def profile_lookup(env=None) -> Callable[[str, str], ToolsetDescriptor | None]:
    """Legacy direct-profile lookup; kept for old imports and unit fixtures.

    Production entries use :func:`registry_lookup` /
    :func:`lookup_from_extension_registry` so the one ``ExtensionRegistry``
    owns parsing and fail-closed duplicate handling.  This helper intentionally
    does not mutate the registry; it exists so older callers/tests that only
    have an env mapping keep working.
    """
    env = os.environ if env is None else env
    diagnostics: list[str] = []
    selected: dict[str, ToolsetDescriptor] = {}
    rejected: set[str] = set()
    raw = str(env.get(PROFILE_ENV) or "").strip()
    if raw:
        try:
            data = _load_profile_document(raw)
        except Exception as exc:  # noqa: BLE001 - malformed profile stays off
            diagnostics.append(f"{KIND}: {exc}")
            data = None
        if data is not None:
            if type(data.get("schema")) is not int or data.get("schema") != PROFILE_SCHEMA:
                diagnostics.append(
                    f"{KIND}: unsupported extension profile schema "
                    f"{data.get('schema')!r}")
            elif not isinstance(data.get("extensions"), list):
                diagnostics.append(f"{KIND}: profile extensions must be a list")
            elif len(data["extensions"]) > MAX_EXTENSIONS:
                diagnostics.append(
                    f"{KIND}: profile has more than {MAX_EXTENSIONS} extensions")
            else:
                catalog = candidate_catalog()
                seen: set[str] = set()
                for index, entry in enumerate(data["extensions"]):
                    label = f"extensions[{index}]"
                    if not isinstance(entry, dict):
                        diagnostics.append(f"{label}: entry must be an object")
                        continue
                    if str(entry.get("kind") or "").strip() != KIND:
                        continue
                    extra = set(entry) - _ENTRY_KEYS
                    if extra:
                        diagnostics.append(
                            f"{label}: unsupported keys {sorted(extra)}")
                        continue
                    extension_id = str(entry.get("id") or "").strip()
                    try:
                        extension_id = _check_id(extension_id)
                    except ToolsetError as exc:
                        diagnostics.append(f"{label}: {exc}")
                        continue
                    if extension_id in rejected:
                        continue
                    if extension_id in seen:
                        diagnostics.append(
                            f"{label}: duplicate mcp-toolset {extension_id}")
                        selected.pop(extension_id, None)
                        rejected.add(extension_id)
                        continue
                    seen.add(extension_id)
                    candidate = catalog.by_id(extension_id)
                    if candidate is None:
                        diagnostics.append(
                            f"{KIND}/{extension_id}: unknown mcp-toolset")
                        continue
                    enabled = entry.get("enabled", True)
                    if type(enabled) is not bool:
                        diagnostics.append(f"{label}: enabled must be a boolean")
                        continue
                    protocol = entry.get("protocol")
                    if protocol is not None and protocol != candidate.protocol:
                        diagnostics.append(
                            f"{label}: incompatible protocol {protocol!r}; "
                            f"expected {candidate.protocol!r}")
                        continue
                    version = entry.get("version")
                    if version is not None and str(version) != candidate.version:
                        diagnostics.append(
                            f"{label}: version mismatch {version!r}; "
                            f"installed {candidate.version!r}")
                        continue
                    if not enabled:
                        selected.pop(extension_id, None)
                        continue
                    selected[extension_id] = replace(
                        candidate, enabled=True, source="unified-profile")

    def lookup(kind: str, extension_id: str) -> ToolsetDescriptor | None:
        if str(kind or "").strip() != KIND:
            return None
        return selected.get(str(extension_id or "").strip().casefold())

    lookup.diagnostics = tuple(diagnostics)  # type: ignore[attr-defined]
    return lookup


def _empty_lookup(diagnostics=()) -> Callable[[str, str], ToolsetDescriptor | None]:
    def lookup(kind: str, extension_id: str) -> ToolsetDescriptor | None:
        return None

    lookup.diagnostics = tuple(diagnostics)  # type: ignore[attr-defined]
    lookup.extension_ids = frozenset()  # type: ignore[attr-defined]
    lookup.registry = None  # type: ignore[attr-defined]
    return lookup


def _registry_diagnostics(registry) -> tuple[str, ...]:
    try:
        inventory = registry.inventory()
    except Exception:  # noqa: BLE001 - diagnostics are best effort
        return ()
    items = inventory.get("diagnostics") if isinstance(inventory, dict) else ()
    return tuple(str(item) for item in (items or ()) if str(item or "").strip())


def registry_lookup(env=None, *, registry=None
                    ) -> Callable[[str, str], ToolsetDescriptor | None]:
    """Assemble the unified registry once and adapt its selected kind.

    This is the production selection path.  The registry owns profile parsing,
    candidate discovery and fail-closed duplicate/disabled/mismatch handling;
    this adapter only snapshots ``selected("mcp-toolset")`` into trusted
    descriptors.  With no unified profile the legacy/default registry selects
    no ``mcp-toolset`` candidate, so the empty lookup is returned without
    scanning any manifests.

    A missing/broken ``plugins.extensions`` package is a diagnostic, not a
    crash: the five core wire tools must keep working in a minimal adapter
    image.  The MCP toolset surface stays off (fail closed).
    """
    env = os.environ if env is None else env
    if registry is None:
        if not str(env.get(PROFILE_ENV) or "").strip():
            return _empty_lookup()
        try:
            root = str(_CEREBELLUM_ROOT)
            if root not in sys.path:
                sys.path.insert(0, root)
            from plugins.extensions import build_registry  # type: ignore
            registry = build_registry(env)
        except Exception as exc:  # noqa: BLE001 - optional registry package
            return _empty_lookup((
                f"{KIND}: unified registry unavailable: "
                f"{type(exc).__name__}: {_bounded_diagnostic(exc)}",
            ))
    lookup = lookup_from_extension_registry(registry)
    report_diagnostics(getattr(lookup, "diagnostics", ()) or ())
    return lookup


def startup_lookup(env=None) -> Callable[[str, str], ToolsetDescriptor | None]:
    """Compatibility entry point: assemble the registry lookup once.

    New code should call :func:`registry_lookup` (or inject the lookup built
    from the runtime's already-created ``ExtensionRegistry``).  Keeping this
    name preserves old module imports and the documented startup contract.
    """
    return registry_lookup(env)


def lookup_from_extension_registry(registry) -> Callable[[str, str], ToolsetDescriptor | None]:
    """Snapshot an existing ``ExtensionRegistry.selected("mcp-toolset")``.

    The caller keeps ownership of profile parsing and candidate registration.
    Every selected spec must carry a trusted :class:`ToolsetDescriptor` (or an
    object exposing one as ``.descriptor``); a corrupt target is skipped with a
    diagnostic so it cannot hide its siblings or break the core wire surface.
    A blocked kind exposes nothing even if a spec was registered.  Inventory
    never exposes the private target.
    """
    selected_fn = getattr(registry, "selected", None)
    blocked_fn = getattr(registry, "is_blocked", None)
    if not callable(selected_fn) or not callable(getattr(registry, "resolve", None)):
        raise ToolsetError(
            "registry does not expose selected(kind)/resolve(kind, id)")

    diagnostics = list(_registry_diagnostics(registry))
    selected: dict[str, ToolsetDescriptor] = {}
    try:
        blocked = bool(blocked_fn(KIND)) if callable(blocked_fn) else False
    except Exception:  # noqa: BLE001 - a broken registry is fail-closed
        blocked = True
    if blocked:
        diagnostics.append(f"{KIND}: kind is blocked; toolsets stay off")
    else:
        try:
            specs = tuple(selected_fn(KIND))
        except Exception as exc:  # noqa: BLE001 - fail closed, keep core alive
            specs = ()
            diagnostics.append(
                f"{KIND}: selected() failed: {type(exc).__name__}")
        for spec in specs:
            extension_id = str(getattr(spec, "id", "") or "").strip()
            if not extension_id:
                diagnostics.append(f"{KIND}: selected spec has no id")
                continue
            if not bool(getattr(spec, "enabled", False)):
                continue
            target = getattr(spec, "target", None)
            descriptor = target if isinstance(target, ToolsetDescriptor) else \
                getattr(target, "descriptor", None)
            if not isinstance(descriptor, ToolsetDescriptor):
                diagnostics.append(
                    f"{KIND}/{extension_id}: registry target is not a trusted "
                    "ToolsetDescriptor")
                continue
            selected[extension_id.casefold()] = replace(
                descriptor, enabled=True,
                source=f"registry:{getattr(spec, 'source', 'unknown')}")

    def lookup(kind: str, extension_id: str) -> ToolsetDescriptor | None:
        if str(kind or "").strip() != KIND:
            return None
        return selected.get(str(extension_id or "").strip().casefold())

    lookup.diagnostics = tuple(diagnostics)  # type: ignore[attr-defined]
    lookup.extension_ids = frozenset(selected)  # type: ignore[attr-defined]
    lookup.registry = registry  # type: ignore[attr-defined]
    return lookup


def register_candidates(registry, *, enabled: bool | None = None) -> list[str]:
    """Register this batch's candidates into an existing ExtensionRegistry.

    This is the explicit bridge for the generic registry work.  It does not
    parse the profile itself and does not start anything.  ``enabled`` defaults
    to each candidate's own (false) flag; an explicit value lets the registry
    owner model a selected fixture entry.
    """
    try:
        from plugins.extensions import ExtensionSpec  # type: ignore
    except ImportError as exc:  # pragma: no cover - minimal adapter image
        raise ToolsetError(
            "plugins.extensions is not installed in this image; package it "
            "before registering mcp-toolset candidates") from exc

    registered = []
    for descriptor in candidate_catalog().descriptors():
        spec = ExtensionSpec(
            kind=KIND, id=descriptor.id, version=descriptor.version,
            protocol=descriptor.protocol,
            enabled=descriptor.enabled if enabled is None else bool(enabled),
            source="mcp-toolset-catalog", target=descriptor,
        )
        registry.register(spec)
        registered.append(descriptor.id)
    return registered


class _Inflight:
    """Per-tool worker accounting that survives a caller timeout."""

    def __init__(self, limit: int):
        self.limit = max(1, int(limit))
        self._lock = threading.Lock()
        self._counts: dict[str, int] = {}

    def try_acquire(self, name: str) -> bool:
        with self._lock:
            count = self._counts.get(name, 0)
            if count >= self.limit:
                return False
            self._counts[name] = count + 1
            return True

    def release(self, name: str) -> None:
        with self._lock:
            count = self._counts.get(name, 0)
            if count <= 1:
                self._counts.pop(name, None)
            elif count:
                self._counts[name] = count - 1

    def count(self, name: str) -> int:
        with self._lock:
            return self._counts.get(name, 0)


class ToolsetProvider:
    """Resolve selected descriptors and serve their tools.

    The provider owns no platform client.  Handlers are called with a copied
    arguments dict; identity/runtime fields are rejected before validation.
    """

    def __init__(self, lookup=None, *, env=None,
                 timeout_s: float = 2.0, catalog: ToolsetCatalog | None = None,
                 max_inflight_per_tool: int = DEFAULT_MAX_INFLIGHT_PER_TOOL):
        self.catalog = catalog or candidate_catalog()
        self.timeout_s = float(timeout_s)
        self._inflight = _Inflight(max_inflight_per_tool)
        self.diagnostics: list[str] = []
        if lookup is None:
            lookup = startup_lookup(env)
        self.diagnostics.extend(getattr(lookup, "diagnostics", ()) or ())
        self._tools: dict[str, tuple[ToolsetDescriptor, ToolSpec]] = {}
        for descriptor in self.catalog.descriptors():
            try:
                selected = lookup(KIND, descriptor.id)
            except Exception as exc:  # noqa: BLE001 - one candidate failure only
                self.diagnostics.append(
                    f"{KIND}/{descriptor.id}: lookup failed: "
                    f"{type(exc).__name__}: {exc}")
                continue
            if selected is None:
                continue
            if selected is True:
                selected = replace(descriptor, enabled=True,
                                   source="lookup")
            if not isinstance(selected, ToolsetDescriptor):
                self.diagnostics.append(
                    f"{KIND}/{descriptor.id}: lookup returned an untrusted "
                    f"{type(selected).__name__}")
                continue
            if not selected.enabled:
                continue
            normalized = _normalize_descriptor(selected, self.diagnostics)
            if normalized is None or normalized.id != descriptor.id:
                if normalized is not None:
                    self.diagnostics.append(
                        f"{KIND}/{descriptor.id}: descriptor id mismatch")
                continue
            for tool in normalized.tools:
                owner = self._tools.get(tool.name)
                if owner is not None:
                    self.diagnostics.append(
                        f"{KIND}/{normalized.id}: duplicate selected tool "
                        f"{tool.name!r}; keeping {owner[0].id}")
                    continue
                self._tools[tool.name] = (normalized, tool)

    def specs(self) -> list[dict]:
        return [
            {"name": tool.name, "description": tool.description,
             "inputSchema": json.loads(json.dumps(tool.inputSchema))}
            for _descriptor, tool in self._tools.values()
        ]

    def owns(self, name: str) -> bool:
        return name in self._tools or name in self.catalog.names()

    def inflight_count(self, name: str) -> int:
        """Workers still running for ``name`` (including callers that timed out)."""
        return self._inflight.count(name)

    def call(self, name: str, arguments: Any = None) -> dict:
        entry = self._tools.get(name)
        if entry is None:
            return {
                "ok": False, "code": "toolset_not_enabled", "tool": name,
                "error": (
                    f"MCP 工具集工具未启用或未知：{name}；"
                    f"仅当 {PROFILE_ENV} 显式选择对应 mcp-toolset 时可用"),
            }
        _descriptor, tool = entry
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, Mapping):
            return {
                "ok": False, "code": "invalid_arguments", "tool": name,
                "path": "$.arguments",
                "error": "tools/call arguments 必须是 JSON 对象",
            }
        args = dict(arguments)
        try:
            _reject_identity_fields(args)
        except PermissionError as exc:
            return {
                "ok": False, "code": "identity_rejected", "tool": name,
                "error": str(exc),
            }
        problem = _argument_error(name, tool.inputSchema, args)
        if problem is not None:
            return problem
        try:
            return _invoke(tool.handler, args, self.timeout_s,
                           tool_name=name, inflight=self._inflight)
        except _ToolsetBusy:
            return {
                "ok": False, "code": "toolset_busy", "tool": name,
                "limit": self._inflight.limit,
                "error": (
                    f"工具集调用并发已达上限（{self._inflight.limit}）；"
                    "仅该工具暂时不可用，其他工具不受影响"),
            }
        except _ToolsetTimeout:
            report_diagnostics([
                f"{KIND}/{name}: call timed out after {self.timeout_s:g}s; "
                "worker keeps its slot until it exits"])
            return {
                "ok": False, "code": "toolset_timeout", "tool": name,
                "timeout_s": self.timeout_s,
                "error": f"工具集调用超时（{self.timeout_s:g}s）；仅本次调用失败",
            }
        except Exception as exc:  # noqa: BLE001 - one tool failure is data
            # Never return handler exception text: it may carry tokens, paths or
            # device data.  The type is enough for operator diagnostics.
            report_diagnostics([
                f"{KIND}/{name}: handler failed with {type(exc).__name__}"])
            return {
                "ok": False, "code": "toolset_error", "tool": name,
                "error": "工具集调用失败；本次调用已隔离，详情不对外返回",
            }


def _reject_identity_fields(arguments: dict) -> None:
    try:
        import agent_tool_profiles
        agent_tool_profiles._reject_identity_fields(arguments)
        return
    except ImportError:  # pragma: no cover - standalone minimal image
        pass
    for key in _IDENTITY_KEYS:
        if key in arguments:
            raise PermissionError(
                f"Task identity/runtime is assigned by the platform: {key}")
    for container in ("payload", "params", "arguments", "request", "options"):
        nested = arguments.get(container)
        if isinstance(nested, dict):
            for key in _IDENTITY_KEYS:
                if key in nested:
                    raise PermissionError(
                        f"Task identity/runtime is assigned by the platform: "
                        f"{container}.{key}")


def _argument_error(name: str, schema: Any, arguments: dict) -> dict | None:
    try:
        import agent_mcp
        return agent_mcp._argument_error(name, schema, arguments)
    except ImportError:  # pragma: no cover - standalone minimal image
        pass
    if not isinstance(schema, dict) or not schema:
        return None
    try:
        import jsonschema
        errors = list(jsonschema.Draft202012Validator(schema).iter_errors(arguments))
    except ImportError:
        required = schema.get("required") if isinstance(schema.get("required"), list) else []
        missing = [key for key in required if key not in arguments]
        if not missing:
            return None
        return {"ok": False, "code": "invalid_arguments", "tool": name,
                "error": f"{name} 缺少必填参数：{', '.join(missing)}",
                "missing": missing}
    if not errors:
        return None
    first = errors[0]
    return {
        "ok": False, "code": "invalid_arguments", "tool": name,
        "error": f"{name} 参数不合法：{getattr(first, 'message', str(first))}",
    }


def _invoke(handler: Callable[[dict], Any], arguments: dict,
            timeout_s: float, *, tool_name: str = "",
            inflight: _Inflight | None = None) -> Any:
    """Run one trusted handler with a bounded, per-tool worker slot.

    The low-cost no-timeout path keeps calling the handler directly.  When a
    timeout is configured, a timed-out worker remains counted in ``inflight``
    until it actually returns, so a stuck handler cannot spawn an unbounded
    number of daemon threads.
    """
    if not timeout_s or timeout_s <= 0:
        try:
            return handler(arguments)
        except Exception:
            raise
        except BaseException as exc:  # noqa: BLE001 - never kill the server
            raise ToolsetError("tool handler aborted") from exc
    if inflight is not None and not inflight.try_acquire(tool_name):
        raise _ToolsetBusy()
    result: queue.Queue = queue.Queue(maxsize=1)

    def run() -> None:
        try:
            try:
                value = handler(arguments)
            except BaseException as exc:  # noqa: BLE001 - re-raised below
                result.put((False, exc))
            else:
                result.put((True, value))
        finally:
            if inflight is not None:
                inflight.release(tool_name)

    thread = threading.Thread(
        target=run, name=f"mcp-toolset-call:{tool_name or 'unknown'}",
        daemon=True)
    try:
        thread.start()
    except BaseException:
        if inflight is not None:
            inflight.release(tool_name)
        raise
    thread.join(timeout_s)
    if thread.is_alive():
        raise _ToolsetTimeout()
    try:
        ok, value = result.get_nowait()
    except queue.Empty as exc:
        raise ToolsetError("tool handler produced no result") from exc
    if ok:
        return value
    if isinstance(value, Exception):
        raise value
    # SystemExit / KeyboardInterrupt from a handler must not escape as a
    # process-level signal; surface only the fixed toolset error.
    raise ToolsetError("tool handler aborted")


def provider(*, lookup=None, env=None, timeout_s: float = 2.0,
             catalog: ToolsetCatalog | None = None,
             max_inflight_per_tool: int = DEFAULT_MAX_INFLIGHT_PER_TOOL
             ) -> ToolsetProvider:
    return ToolsetProvider(
        lookup, env=env, timeout_s=timeout_s, catalog=catalog,
        max_inflight_per_tool=max_inflight_per_tool)


def enabled_specs(*, lookup=None, env=None) -> list[dict]:
    return provider(lookup=lookup, env=env).specs()


def is_toolset_name(name: str) -> bool:
    return str(name or "").startswith(TOOL_PREFIX)
