"""Unified extension registry/profile.

This is the first batch of the platform plugin contract.  It deliberately
reuses the existing lifecycle instead of adding a second loader:

* telemetry candidates come from :mod:`plugins` (``plugin.yaml``);
* shadow-watcher candidates come from the isolated evaluator namespace
  (``shadow_watchers/<id>/manifest.json``), and still run through
  ``ShadowWatcherService``'s bounded worker;
* human-input candidates come from declarative
  ``human_inputs/<id>/manifest.json`` aliases and only feed the existing
  human-judgment normalization gate (no code execution);
* action/teleop candidates come from the shipped trusted
  :mod:`plugins.motion_providers` whitelist.  A unified profile may select one
  of those IDs; it can never name a module, callable, or arbitrary file for the
  host to load.

``CEREBELLUM_EXTENSION_PROFILE`` is a single explicit JSON document (inline or
a path).  When set it is the source of truth for every wired kind.  When unset
the legacy selections are preserved: telemetry manifests plus, if present,
``CEREBELLUM_SHADOW_WATCHER_PROFILE``; action/teleop keep the built-in identity
provider.

``telemetry``, ``shadow-watcher``, ``panel``, ``watcher``, ``monitor``,
``mcp-toolset``, ``human-input``, ``vla``, ``rap``, ``action`` and ``teleop``
also have production consumers.  Watcher/monitor candidates mirror the shipped
``launch.providers.BUILTIN_PROVIDER_CATALOG``; the host still renders argv and
owns admission, files, env, permissions and process lifecycle.  ``mcp-toolset``
candidates are data-only manifests under ``plugins/mcp_toolsets/`` that name an
in-process, read-only descriptor installed by the host provider.  The built-in
sample lives in ``platform/mcp_toolsets.py``; additional trusted descriptors
live in the plugin package's ``plugins/mcp_toolsets/_contrib/`` static Python
allowlist.  A manifest cannot carry code, a module/path or a device/client
reference.  ``human-input`` candidates are
declarative alias maps that only feed the existing human-judgment edge
normalization through the host-owned ``operator_input`` channel (no code
execution, no caller-supplied source).  VLA/RAP candidates are declarative JSON
manifests under ``plugins/device_providers``; their consumers still own
endpoint, credential, Describe and write validation, and provider rows never
enter the persistent user registries.  ``action``/``teleop`` candidates are
pure in-process data adapters from the shipped ``plugins.motion_providers``
whitelist; the host owns request validation, leases, confirmation, broker
authority and robot dispatch.  No remaining kind is advertised as wired.
"""
from __future__ import annotations

import importlib.util
import json
import math
import os
import re
import threading
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable, Protocol, runtime_checkable

from . import PluginManifest, discover as discover_telemetry_manifests
from .human_inputs import (
    HUMAN_INPUT_KIND,
    HUMAN_INPUT_PROTOCOL,
    REAL_INPUT_CHANNELS,
    candidates as human_input_candidates,
    selection_diagnostics as human_input_diagnostics,
)
from .panels import (
    PanelManifest,
    PANEL_PROTOCOL,
    discover_manifests as discover_panel_manifests,
)
from .shadow_watchers.profile import (
    DEFAULT_SAMPLE_INTERVAL_S,
    MAX_PLUGINS,
    MAX_PROFILE_BYTES,
    MAX_SAMPLE_INTERVAL_S,
    MIN_SAMPLE_INTERVAL_S,
    LoadedProfile,
    ProfileError,
    ShadowPluginSpec,
    discover_manifests as discover_shadow_manifests,
    load_profile as load_legacy_shadow_profile,
    resolve_profile_path,
    sanitize_message,
)

PROFILE_ENV = "CEREBELLUM_EXTENSION_PROFILE"
PROFILE_SCHEMA = 1
MAX_EXTENSIONS = 32
EXTENSION_ID_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
_ENTRY_PART_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# Absolute paths inside a diagnostic are redacted for the public inventory.
_ABS_PATH_RE = re.compile(r"(?<![\w:/])/(?:[^\s/:'\"]+/)+[^\s/:'\"]+")
CEREBELLUM_ROOT = Path(__file__).resolve().parents[1]

# The complete reserved vocabulary.  Order is the deterministic delivery order.
EXTENSION_KINDS = (
    "watcher",
    "shadow-watcher",
    "monitor",
    "action",
    "teleop",
    "mcp-toolset",
    "panel",
    "human-input",
    "telemetry",
    "vla",
    "rap",
)
# Kinds with a production consumer in this batch.  ``vla``/``rap`` consume the
# trusted declarative manifests through the same host-built registry; the
# consumers (data_sources.vla_registry / system0_registry) still own endpoint,
# credential and write validation.
WIRED_KINDS = frozenset({
    "telemetry", "shadow-watcher", "panel", "watcher", "monitor",
    "mcp-toolset", HUMAN_INPUT_KIND, "vla", "rap", "action", "teleop",
})
DEVICE_KINDS = frozenset({"vla", "rap"})
# Ephemeral provider kinds are data-only manifests; a duplicate candidate is
# ambiguous even though the consumer would validate the endpoint later.
DEVICE_PROVIDER_PROTOCOLS = {
    "vla": "vla-registry-v1",
    "rap": "rap-connection-v1",
}
# Trusted launch providers are declarative argv adapters, never executable
# third-party code: the host resolves them through
# ``launch.providers.BUILTIN_PROVIDER_CATALOG`` and still owns the context,
# files, env, admission and process lifecycle.
LAUNCH_PROVIDER_PROTOCOL = "launch-provider-v1"
LAUNCH_PROVIDER_VERSION = "1"
LAUNCH_KINDS = frozenset({"watcher", "monitor"})
# Trusted MCP toolsets are in-process, read-only descriptors.  A declarative
# manifest under ``plugins/mcp_toolsets/`` may select a descriptor by id, but
# it can never name an entry point, device handle or client write reference.
MCP_TOOLSET_PROTOCOL = "mcp-toolset-v1"
MCP_TOOLSET_KINDS = frozenset({"mcp-toolset"})
# Motion providers are pure in-process data adapters from the shipped
# ``plugins.motion_providers`` whitelist.  The profile only names an ID; it
# never supplies or imports executable code.
ACTION_POLICY_PROTOCOL = "action-policy-v1"
TELEOP_MAPPING_PROTOCOL = "teleop-mapping-v1"
MOTION_KINDS = frozenset({"action", "teleop"})
# Kinds whose selection must fail closed on bad/duplicate/unknown profile
# entries instead of silently reverting to the built-in implementation.
FAIL_CLOSED_KINDS = frozenset(
    LAUNCH_KINDS | MCP_TOOLSET_KINDS | DEVICE_KINDS | MOTION_KINDS)
# Spacing used by the device/motion integration branches.
_CONFLICT_KINDS = FAIL_CLOSED_KINDS
KIND_PROTOCOLS = {
    "telemetry": "plugin-manifest-v1",
    "shadow-watcher": "stdin-json-v1",
    "panel": PANEL_PROTOCOL,
    "watcher": LAUNCH_PROVIDER_PROTOCOL,
    "monitor": LAUNCH_PROVIDER_PROTOCOL,
    "mcp-toolset": MCP_TOOLSET_PROTOCOL,
    HUMAN_INPUT_KIND: HUMAN_INPUT_PROTOCOL,
    **DEVICE_PROVIDER_PROTOCOLS,
    "action": ACTION_POLICY_PROTOCOL,
    "teleop": TELEOP_MAPPING_PROTOCOL,
}
# Built-in discovery always wins a same-key conflict with an added source.
BUILTIN_CANDIDATE_PRIORITY = 100
KIND_ORDER = {kind: index for index, kind in enumerate(EXTENSION_KINDS)}
_TELEMETRY_MANIFEST_KINDS = frozenset({
    "telemetry-source", "host-agent-observer", "telemetry",
})
_PROFILE_KEYS = frozenset({"schema", "extensions", "sample_interval_s"})
_ENTRY_KEYS = frozenset({
    "kind", "id", "enabled", "protocol", "version", "channel",
})
# A mcp-toolset manifest is data only: it names a trusted descriptor installed
# by the host catalog (built-in sample or a plugin-package static contribution).
# It has no entry point/module/path/code/device/client field.
_MCP_TOOLSET_MANIFEST_KEYS = frozenset({
    "kind", "id", "version", "protocol", "enabled",
})
MAX_MCP_TOOLSET_MANIFEST_BYTES = 16 * 1024
MCP_TOOLSET_ROOT = Path(__file__).resolve().parent / "mcp_toolsets"


class ExtensionError(ValueError):
    """A candidate/profile entry that must not be activated."""


@dataclass(frozen=True)
class ExtensionSpec:
    """One selected extension.

    ``target`` is the internal consumer object (a PluginManifest or a
    ShadowPluginSpec).  It is intentionally absent from :meth:`public`:
    inventory never exposes install paths or executable entry points.
    """

    kind: str
    id: str
    version: str
    protocol: str
    enabled: bool
    source: str
    target: Any = field(default=None, repr=False, compare=False)
    detail: str = ""
    # Host-granted input channel for human-input specs.  It is deliberately
    # absent from the manifest (a package cannot claim a source) and is set
    # only by a trusted unified-profile entry.
    channel: str | None = None

    def public(self) -> dict:
        item = {
            "kind": self.kind,
            "id": self.id,
            "version": self.version,
            "protocol": self.protocol,
            "enabled": bool(self.enabled),
            "source": self.source,
        }
        if self.detail:
            item["detail"] = _safe_text(self.detail)
        if self.channel:
            item["channel"] = self.channel
        return item


def _safe_text(value, *, limit: int = 240, fallback: str = "unknown error") -> str:
    """Best-effort diagnostic text that cannot abort a candidate inventory.

    A candidate source may hand us arbitrary objects (custom ``__str__`` /
    ``__bool__``); converting one of those must never take down the whole
    diagnostic pass.  We therefore avoid truthiness and isolate ``str()``.
    """
    if value is None:
        return fallback
    try:
        raw = str(value)
    except Exception:  # noqa: BLE001 - diagnostics are best effort
        raw = "<unprintable %s>" % type(value).__name__
    try:
        text = " ".join(raw.replace("\x00", " ").split())
    except Exception:  # noqa: BLE001
        text = type(value).__name__
    text = text.replace(str(CEREBELLUM_ROOT) + os.sep, "")
    text = text.replace(str(CEREBELLUM_ROOT), ".")
    text = _ABS_PATH_RE.sub("<path>", text)
    return text[:limit] or fallback


def _key(kind: str, extension_id: str) -> tuple[str, str]:
    return str(kind), str(extension_id).casefold()


def _check_kind(kind: str) -> str:
    if kind not in KIND_ORDER:
        raise ExtensionError(f"unknown extension kind {kind!r}")
    return kind


def _text(value, *, limit: int = 0) -> str:
    """Safe string conversion for untrusted candidate fields (no truthiness)."""
    if value is None:
        return ""
    try:
        text = str(value).strip()
    except Exception:  # noqa: BLE001 - an invalid candidate is diagnosed below
        text = ""
    if limit and len(text) > limit:
        return ""
    return text


def _check_id(extension_id) -> str:
    value = _text(extension_id)
    if not EXTENSION_ID_RE.match(value) or value in (".", ".."):
        raise ExtensionError(f"unsafe extension id {value!r}")
    return value


def _check_version(version) -> str:
    value = _text(version)
    if not value or len(value) > 32:
        raise ExtensionError("version is missing or too long")
    return value


def _check_protocol(protocol) -> str:
    value = _text(protocol)
    if not value or len(value) > 64:
        raise ExtensionError("protocol is missing or too long")
    return value


@runtime_checkable
class ExtensionCandidateSource(Protocol):
    """Trusted, in-process provider of extension candidates (one or more kinds).

    ``candidates()`` is discovery only: implementations must not import plugin
    code, start workers/threads, touch devices, or perform network I/O.  The
    returned specs carry their own ``kind``/``protocol``; the registry validates
    them and never exposes their ``target``.  Exceptions are isolated by
    :class:`ExtensionCandidateCatalog` and become inventory diagnostics.

    Optional attributes understood by the catalog:

    * ``name``: short origin label used in conflict/failure diagnostics.
    * ``diagnostics``: iterable of extra errors produced during discovery.
    """

    name: str

    def candidates(self) -> Iterable[ExtensionSpec]:
        ...


class ExtensionCandidateCatalog:
    """Register candidates from built-in discovery and pluggable sources.

    Duplicates are resolved deterministically: the existing entry wins unless
    the newcomer has a strictly higher priority (built-ins use 100, external
    sources default to 0).  Conflicts and source failures are recorded as
    diagnostics instead of raising, so one bad family cannot hide the rest.
    """

    def __init__(self):
        self._lock = threading.RLock()
        self._items: dict[tuple[str, str], tuple[int, int, str, ExtensionSpec]] = {}
        self._diagnostics: list[str] = []
        self._next_order = 0
        # A duplicated/invalid candidate is not "first one wins" for kinds with
        # an executable, device-writing or motion-dispatch consumer: the catalog
        # records the kind and build_registry blocks the whole kind.
        self._conflicted_kinds: set[str] = set()
        self._failed_kinds: set[str] = set()

    @property
    def diagnostics(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._diagnostics)

    @property
    def conflicted_kinds(self) -> tuple[str, ...]:
        """Kinds blocked by an ambiguous, duplicate or invalid candidate."""
        with self._lock:
            return tuple(sorted(self._conflicted_kinds | self._failed_kinds))

    @property
    def fail_closed_conflicts(self) -> tuple[str, ...]:
        """Backward-compatible name for all fail-closed candidate conflicts."""
        return self.conflicted_kinds

    @property
    def launch_conflicts(self) -> tuple[str, ...]:
        """Backward-compatible name for conflict-blocked launch kinds."""
        with self._lock:
            return tuple(sorted(
                (self._conflicted_kinds | self._failed_kinds) & LAUNCH_KINDS))

    def add(self, spec: ExtensionSpec, *, origin: str = "candidate",
            priority: int = 0) -> bool:
        label = _safe_text(origin, limit=80, fallback="candidate")
        try:
            kind_hint = _text(getattr(spec, "kind", "")).casefold()
        except Exception:  # noqa: BLE001 - a hostile object must not escape
            kind_hint = ""
        try:
            if not isinstance(spec, ExtensionSpec):
                raise ExtensionError("candidate is not an ExtensionSpec")
            kind = _check_kind(spec.kind)
            extension_id = _check_id(spec.id)
            version = _check_version(spec.version)
            protocol = _check_protocol(spec.protocol)
            if kind in WIRED_KINDS and protocol != KIND_PROTOCOLS[kind]:
                raise ExtensionError(
                    f"incompatible protocol {protocol!r} for {kind}")
            clean = replace(spec, kind=kind, id=extension_id, version=version,
                            protocol=protocol)
        except Exception as exc:  # noqa: BLE001 - one bad candidate is isolated
            with self._lock:
                self._diagnostics.append(f"{label}: {_safe_text(exc)}")
                if kind_hint in FAIL_CLOSED_KINDS:
                    self._failed_kinds.add(kind_hint)
            return False
        key = _key(kind, extension_id)
        with self._lock:
            existing = self._items.get(key)
            if existing is not None:
                old_priority, _, old_origin, old_spec = existing
                # Bundled watcher/monitor packages are inert (enabled=False).
                # A trusted in-process source may explicitly enable that same
                # id without making the default path ambiguous.  Two enabled
                # declarations (or two inert ones) remain a hard conflict.
                # The replacement rule is launch-only; MCP toolsets and device
                # providers have no inert bundled declarations and stay strictly
                # fail closed.
                if (kind in LAUNCH_KINDS and not old_spec.enabled
                        and clean.enabled):
                    self._items[key] = (int(priority), self._next_order,
                                        label, clean)
                    self._next_order += 1
                    self._diagnostics.append(
                        f"{kind}/{extension_id}: enabled candidate {label} "
                        f"replaces inert bundled declaration")
                    return True
                if kind in FAIL_CLOSED_KINDS:
                    self._conflicted_kinds.add(kind)
                if priority > old_priority:
                    self._diagnostics.append(
                        f"{kind}/{extension_id}: candidate conflict; "
                        f"{label} overrides {old_origin}")
                    self._items[key] = (int(priority), self._next_order,
                                        label, clean)
                    self._next_order += 1
                    return True
                self._diagnostics.append(
                    f"{kind}/{extension_id}: candidate conflict; kept "
                    f"{old_origin} (priority {old_priority}), ignored {label}")
                return False
            self._items[key] = (int(priority), self._next_order, label, clean)
            self._next_order += 1
            return True

    def add_source(self, source: ExtensionCandidateSource, *,
                   priority: int = 0) -> int:
        """Consume one source; return how many candidates were accepted."""
        try:
            name = getattr(source, "name", type(source).__name__)
        except Exception:  # noqa: BLE001 - even __getattribute__ can be hostile
            name = type(source).__name__
        label = _safe_text(name, limit=80, fallback=type(source).__name__)
        try:
            candidates = list(source.candidates())
        except Exception as exc:  # noqa: BLE001 - one family must not hide others
            with self._lock:
                self._diagnostics.append(
                    f"{label}: candidate source failed: "
                    f"{type(exc).__name__}: {_safe_text(exc)}")
            return 0
        accepted = 0
        for candidate in candidates:
            if self.add(candidate, origin=label, priority=priority):
                accepted += 1
        try:
            extra = tuple(getattr(source, "diagnostics", ()) or ())
        except Exception as exc:  # noqa: BLE001 - diagnostic field is optional
            extra = (f"diagnostics unreadable: {type(exc).__name__}",)
        with self._lock:
            for item in extra:
                text = _safe_text(item, fallback="")
                if text:
                    self._diagnostics.append(f"{label}: {text}")
        return accepted

    def candidates(self) -> dict[tuple[str, str], ExtensionSpec]:
        with self._lock:
            ordered = sorted(
                self._items.items(),
                key=lambda item: (KIND_ORDER[item[1][3].kind],
                                  item[1][3].id.casefold()))
            return {key: entry[3] for key, entry in ordered}


class ExtensionRegistry:
    """Small register/resolve/inventory/unregister surface.

    The registry holds only selected specs; consumers must resolve through it.
    All mutations are lock-protected so a read-only HTTP inventory can run while
    boot-time status is being recorded.
    """

    def __init__(self, profile_source: str = "default", *,
                 diagnostics=(), sample_interval_s: float = DEFAULT_SAMPLE_INTERVAL_S):
        self.profile_source = profile_source
        self.sample_interval_s = float(sample_interval_s)
        self._lock = threading.RLock()
        self._specs: dict[tuple[str, str], ExtensionSpec] = {}
        self._status: dict[tuple[str, str], str] = {}
        self._detail: dict[tuple[str, str], str] = {}
        # Every trusted installed candidate, not just the profile selection.
        # ``build_registry`` fills this after discovery; it is exposed only
        # through the management endpoint (never through the legacy inventory).
        self._candidates: tuple[ExtensionSpec, ...] = ()
        self._diagnostics: list[str] = []
        for item in diagnostics:
            text = _safe_text(item, fallback="")
            if text:
                self._diagnostics.append(text)
        self._shadow_diagnostics: list[str] = []
        # Fail-closed marker per kind.  A blocked kind must never silently fall
        # back to the shipped provider when a unified profile or a candidate
        # source was ambiguous/duplicated/invalid.
        self._blocked: dict[str, str] = {}

    # -- registration -----------------------------------------------------
    def register(self, spec: ExtensionSpec) -> ExtensionSpec:
        kind = _check_kind(spec.kind)
        extension_id = _check_id(spec.id)
        if spec.protocol not in KIND_PROTOCOLS.values() and kind in WIRED_KINDS:
            raise ExtensionError(f"incompatible protocol {spec.protocol!r}")
        if kind in WIRED_KINDS and spec.protocol != KIND_PROTOCOLS[kind]:
            raise ExtensionError(
                f"incompatible protocol {spec.protocol!r} for {kind}")
        version = _check_version(spec.version)
        key = _key(kind, extension_id)
        with self._lock:
            if key in self._specs:
                raise ExtensionError(
                    f"duplicate extension {kind}/{extension_id}")
            clean = replace(spec, kind=kind, id=extension_id, version=version,
                            protocol=_check_protocol(spec.protocol),
                            detail=_safe_text(spec.detail) if spec.detail else "")
            self._specs[key] = clean
            self._status[key] = "selected" if clean.enabled else "disabled"
            return clean

    def unregister(self, kind: str, extension_id: str) -> bool:
        key = _key(kind, extension_id)
        with self._lock:
            self._status.pop(key, None)
            self._detail.pop(key, None)
            return self._specs.pop(key, None) is not None

    def resolve(self, kind: str, extension_id: str) -> ExtensionSpec | None:
        with self._lock:
            return self._specs.get(_key(kind, extension_id))

    def block_kind(self, kind: str, reason: str) -> None:
        """Mark a launch kind unselectable (duplicate/ambiguous/invalid)."""
        kind = _check_kind(kind)
        text = _safe_text(reason)
        with self._lock:
            previous = self._blocked.get(kind)
            self._blocked[kind] = previous or text
            message = f"{kind}: blocked: {text}"
            if message not in self._diagnostics:
                self._diagnostics.append(message)

    def blocked_reason(self, kind: str) -> str | None:
        with self._lock:
            return self._blocked.get(str(kind or "").strip().lower())

    def is_blocked(self, kind: str) -> bool:
        return self.blocked_reason(kind) is not None

    def clear_block(self, kind: str) -> None:
        """Clear a fail-closed marker (used only when freezing boot selection)."""
        with self._lock:
            self._blocked.pop(str(kind or "").strip().lower(), None)

    # -- status / inventory ----------------------------------------------
    def set_status(self, kind: str, extension_id: str, status: str, *,
                   detail: str | None = None) -> None:
        key = _key(kind, extension_id)
        with self._lock:
            if key not in self._specs:
                return
            self._status[key] = _safe_text(status, limit=40) or "unknown"
            if detail:
                self._detail[key] = _safe_text(detail)
            else:
                self._detail.pop(key, None)

    def add_diagnostic(self, message: str, *, shadow: bool = False) -> None:
        text = _safe_text(message)
        with self._lock:
            self._diagnostics.append(text)
            if shadow:
                self._shadow_diagnostics.append(text)

    def specs(self, kind: str | None = None) -> tuple[ExtensionSpec, ...]:
        with self._lock:
            items = [
                spec for (item_kind, _), spec in self._specs.items()
                if kind is None or item_kind == kind
            ]
        return tuple(sorted(
            items, key=lambda item: (KIND_ORDER[item.kind], item.id.casefold())))

    def selected(self, kind: str) -> tuple[ExtensionSpec, ...]:
        # A fail-closed kind must expose nothing through the selection API even
        # if an earlier entry was registered before the ambiguity was noticed.
        if self.is_blocked(kind):
            return ()
        return tuple(item for item in self.specs(kind) if item.enabled)

    def candidates_payload(self) -> list[dict]:
        """Public installed candidates for the management UI.

        Same boundary as :meth:`ExtensionSpec.public`: no ``target``, install
        path, endpoint or credential.  ``base`` lets the UI mutually exclude
        launch variants that delegate to the same built-in runner.
        """
        items = []
        for spec in self._candidates:
            item = {
                "kind": spec.kind,
                "id": spec.id,
                "version": spec.version,
                "protocol": spec.protocol,
                "source": spec.source,
            }
            if spec.detail:
                item["detail"] = _safe_text(spec.detail)
            if spec.kind in LAUNCH_KINDS:
                item["base"] = _text(getattr(spec.target, "base", None)) or spec.id
            items.append(item)
        return items

    def telemetry_manifests(self, *, enabled_only: bool = True) -> tuple[PluginManifest, ...]:
        items = self.selected("telemetry") if enabled_only else self.specs("telemetry")
        return tuple(
            item.target for item in items
            if isinstance(item.target, PluginManifest))

    def shadow_profile(self) -> LoadedProfile:
        """Translate selected shadow specs into the existing loader profile."""
        if self.profile_source == "legacy":
            return self._legacy_shadow_profile
        specs = self.selected("shadow-watcher")
        if not specs:
            return LoadedProfile(False)
        errors = tuple(self._shadow_diagnostics)
        return LoadedProfile(
            True,
            tuple(item.target for item in specs
                  if isinstance(item.target, ShadowPluginSpec)),
            errors,
            self.sample_interval_s,
            source="extensions:%s" % PROFILE_ENV,
        )

    def inventory(self) -> dict:
        with self._lock:
            statuses = dict(self._status)
            details = dict(self._detail)
            diagnostics = list(self._diagnostics)
        extensions = []
        for spec in self.specs():
            key = _key(spec.kind, spec.id)
            item = spec.public()
            item["status"] = statuses.get(
                key, "selected" if spec.enabled else "disabled")
            item["status_scope"] = (
                "runtime" if spec.kind in ("telemetry", "shadow-watcher")
                else "selection")
            detail = details.get(key)
            if detail:
                item["detail"] = detail
            if spec.kind == "mcp-toolset":
                # Inventory must describe the tools a caller can actually
                # invoke: a disabled entry or a blocked/ambiguous kind exposes
                # none, even though the declaration stays visible for triage.
                callable_now = bool(spec.enabled) and not self.is_blocked(
                    "mcp-toolset")
                tools = []
                if callable_now:
                    for tool in getattr(spec.target, "tools", ()) or ():
                        name = str(getattr(tool, "name", "") or "").strip()
                        if name:
                            tools.append(name)
                item["callable"] = callable_now
                item["tools"] = sorted(tools)
            extensions.append(item)
        return {
            "schema": PROFILE_SCHEMA,
            "ok": True,
            "source": self.profile_source,
            "sample_interval_s": self.sample_interval_s,
            "kinds": [
                {
                    "kind": kind,
                    "protocol": KIND_PROTOCOLS.get(kind),
                    "wired": kind in WIRED_KINDS,
                    "blocked": self.is_blocked(kind),
                }
                for kind in EXTENSION_KINDS
            ],
            "extensions": extensions,
            "diagnostics": diagnostics,
        }

    # -- legacy bridge ----------------------------------------------------
    _legacy_shadow_profile: LoadedProfile = LoadedProfile(False)


def _telemetry_candidate(manifest: PluginManifest) -> ExtensionSpec | None:
    if manifest.kind not in _TELEMETRY_MANIFEST_KINDS:
        return None
    if not EXTENSION_ID_RE.match(manifest.name):
        raise ExtensionError(f"unsafe plugin name {manifest.name!r}")
    module, separator, factory = manifest.entry.partition(":")
    if (not separator or not _ENTRY_PART_RE.match(module)
            or not _ENTRY_PART_RE.match(factory)):
        raise ExtensionError(
            "entry must be a safe module:factory identifier")
    return ExtensionSpec(
        kind="telemetry",
        id=manifest.name,
        version=_check_version(manifest.version),
        protocol=KIND_PROTOCOLS["telemetry"],
        enabled=bool(manifest.enabled),
        source="manifest",
        target=manifest,
    )


def _shadow_candidate(spec: ShadowPluginSpec) -> ExtensionSpec:
    return ExtensionSpec(
        kind="shadow-watcher",
        id=_check_id(spec.id),
        version=_check_version(spec.version),
        protocol=KIND_PROTOCOLS["shadow-watcher"],
        enabled=True,
        source="manifest",
        target=spec,
    )


def _panel_candidate(manifest: PanelManifest) -> ExtensionSpec:
    return ExtensionSpec(
        kind="panel",
        id=_check_id(manifest.id),
        version=_check_version(manifest.version),
        protocol=manifest.protocol,
        enabled=bool(manifest.enabled),
        source="panel-manifest",
        target=manifest,
    )


class _PanelCandidateSource:
    """Built-in data-only panel source shipped with the backend package."""

    name = "builtin:panel"

    def __init__(self, root: Path | str | None = None):
        self._root = root
        self.diagnostics: tuple[str, ...] = ()

    def candidates(self) -> Iterable[ExtensionSpec]:
        manifests, errors = discover_panel_manifests(self._root)
        self.diagnostics = tuple("panel: " + error for error in errors)
        return tuple(_panel_candidate(manifest) for manifest in manifests)


class _LaunchProviderCandidateSource:
    """Expose the shipped watcher/monitor argv builders as candidates.

    ``launch.providers.BUILTIN_PROVIDER_CATALOG`` remains the single source of
    truth for the actual commands.  This adapter only mirrors its kind/id table
    into the unified catalog; ``target`` is the trusted ``LaunchProvider``
    object, and the host consumes it through ``launch.providers`` (never by
    executing a string from the profile).  Import is lazy because the plugin
    package also runs in bare checkouts where the platform path is absent; a
    missing catalog is a diagnostic, and a unified profile that selects one of
    these kinds then fails closed instead of pretending the kind is wired.
    """

    name = "builtin:launch-provider"

    def __init__(self):
        self.diagnostics: tuple[str, ...] = ()

    def candidates(self) -> Iterable[ExtensionSpec]:
        try:
            from launch.providers import (
                BUILTIN_PROVIDER_CATALOG,
                LaunchProvider,
            )
        except Exception as exc:  # noqa: BLE001 - optional platform package
            self.diagnostics = (
                "launch provider catalog unavailable: "
                f"{type(exc).__name__}: {_safe_text(exc)}",)
            return ()
        items: list[ExtensionSpec] = []
        errors: list[str] = []
        for kind in sorted(LAUNCH_KINDS):
            providers = BUILTIN_PROVIDER_CATALOG.get(kind) or {}
            for provider_id, provider in sorted(providers.items()):
                try:
                    if not isinstance(provider, LaunchProvider):
                        raise ExtensionError(
                            "built-in launch provider has an unexpected type")
                    if provider.kind != kind or provider.id != provider_id:
                        raise ExtensionError(
                            "built-in launch provider kind/id mismatch")
                    items.append(ExtensionSpec(
                        kind=kind,
                        id=_check_id(provider_id),
                        version=LAUNCH_PROVIDER_VERSION,
                        protocol=LAUNCH_PROVIDER_PROTOCOL,
                        enabled=True,
                        source="builtin-provider",
                        target=provider,
                    ))
                except ExtensionError as exc:
                    errors.append(f"{kind}/{provider_id}: {_safe_text(exc)}")
        self.diagnostics = tuple(errors)
        return tuple(items)


class _LaunchProviderPackageSource:
    """Built-in data-only watcher/monitor provider packages.

    Manifests live under ``plugins/launch_providers/manifests`` and are inert
    until the unified profile selects one.  Discovery imports neither the
    package module nor plugin code; the generic catalog consumes the returned
    ``ExtensionSpec`` rows exactly like any other trusted source.
    """

    name = "builtin:launch-provider-package"

    def __init__(self, root: Path | str | None = None):
        self._root = root
        self.diagnostics: tuple[str, ...] = ()

    def candidates(self) -> Iterable[ExtensionSpec]:
        try:
            from .launch_providers import candidates as package_candidates
        except Exception as exc:  # noqa: BLE001 - optional package
            self.diagnostics = (
                "launch provider package unavailable: "
                f"{type(exc).__name__}: {_safe_text(exc)}",)
            return ()
        specs, errors = package_candidates(self._root)
        diagnostics = []
        for error in errors:
            text = _safe_text(error, fallback="")
            if text:
                diagnostics.append("launch-provider: " + text)
        self.diagnostics = tuple(diagnostics)
        return specs


class _DeviceProviderCandidateSource:
    """Expose trusted declarative VLA/RAP manifests as registry candidates.

    The manifests are plain JSON under ``plugins/device_providers``.  This
    adapter only contributes candidates: the VLA/System0 consumers still apply
    their endpoint, credential, discovery and write validation.  Import is lazy
    because :mod:`plugins.device_providers` imports this module for
    ``ExtensionSpec``; discovering built-ins here would also duplicate the
    legacy JSON/YAML rows, so only real manifests are returned.
    """

    name = "builtin:device-provider"

    def __init__(self, root: Path | str | None = None):
        self._root = root
        self.diagnostics: tuple[str, ...] = ()

    def candidates(self) -> Iterable[ExtensionSpec]:
        try:
            from . import device_providers
            specs, errors = device_providers.discover(root=self._root)
        except Exception as exc:  # noqa: BLE001 - optional platform package
            self.diagnostics = (
                "device provider catalog unavailable: "
                f"{type(exc).__name__}: {_safe_text(exc)}",)
            return ()
        self.diagnostics = tuple(_safe_text(error) for error in errors)
        return tuple(
            spec for spec in specs if spec.source != "builtin")


class _HumanInputCandidateSource:
    """Built-in declarative human-input alias packages.

    Manifests are plain JSON under ``plugins/human_inputs/<id>/``.  This source
    only contributes candidates to the central catalog; the actual channel
    binding stays a trusted profile entry and the host-owned edge code still
    runs every judgment gate.  Discovery never imports package code or starts a
    worker.
    """

    name = "builtin:human-input"

    def __init__(self, root: Path | str | None = None):
        self._root = root
        self.diagnostics: tuple[str, ...] = ()

    def candidates(self) -> Iterable[ExtensionSpec]:
        specs, errors = human_input_candidates(self._root)
        self.diagnostics = tuple("human-input: " + error for error in errors)
        return tuple(specs)


class _MCPToolsetCandidateSource:
    """Declarative candidates from ``plugins/mcp_toolsets/<id>/manifest.json``.

    The manifest is strictly data: it may only name a trusted descriptor that
    is already installed in the host catalog (the built-in sample or a
    plugin-package static contribution allowlisted in
    ``plugins/mcp_toolsets/_contrib``).  It cannot declare an entry point,
    module/path, import a module, carry device state or name a client write
    reference.  Discovery reads JSON; it never executes manifest content or
    starts a worker.  An unknown/mismatched manifest is a diagnostic and yields
    no candidate, so a profile that selects it fails closed.
    """

    name = "builtin:mcp-toolset"

    def __init__(self, root: Path | str | None = None):
        self._root = Path(root) if root is not None else MCP_TOOLSET_ROOT
        self.diagnostics: tuple[str, ...] = ()
        self._catalog_diagnostics: tuple[str, ...] = ()

    def _catalog(self):
        try:
            import mcp_toolsets  # type: ignore
        except Exception as exc:  # noqa: BLE001 - optional platform package
            self.diagnostics = (
                "trusted mcp-toolset catalog unavailable: "
                f"{type(exc).__name__}",)
            self._catalog_diagnostics = self.diagnostics
            return None
        catalog = mcp_toolsets.candidate_catalog()
        # A broken plugin contribution is a diagnostic; the built-in sample
        # remains available and the core wire surface is unaffected.
        self._catalog_diagnostics = tuple(catalog.diagnostics)
        return catalog

    def candidates(self) -> Iterable[ExtensionSpec]:
        if not self._root.is_dir():
            self.diagnostics = self._catalog_diagnostics
            return ()
        catalog = self._catalog()
        if catalog is None:
            return ()
        items: list[ExtensionSpec] = []
        errors: list[str] = list(self._catalog_diagnostics)
        for child in sorted(self._root.iterdir()):
            # ``_contrib`` is the package's code allowlist and ``__pycache__``
            # is generated Python state; neither is a declarative candidate.
            # Other underscore-bearing ids were always accepted, so do not
            # skip every '_' directory.
            if (not child.is_dir()
                    or child.name.startswith(".")
                    or child.name in ("_contrib", "__pycache__")):
                continue
            manifest = child / "manifest.json"
            try:
                if not manifest.is_file():
                    raise ExtensionError("manifest.json is missing")
                size = manifest.stat().st_size
                if size <= 0 or size > MAX_MCP_TOOLSET_MANIFEST_BYTES:
                    raise ExtensionError(
                        f"manifest size {size} is outside "
                        f"(0, {MAX_MCP_TOOLSET_MANIFEST_BYTES}]")
                data = json.loads(manifest.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    raise ExtensionError("manifest top level must be an object")
                extra = set(data) - _MCP_TOOLSET_MANIFEST_KEYS
                if extra:
                    raise ExtensionError(
                        f"unsupported manifest keys {sorted(extra)}")
                if str(data.get("kind") or "").strip() != "mcp-toolset":
                    raise ExtensionError("kind must be mcp-toolset")
                extension_id = _check_id(str(data.get("id") or "").strip())
                if child.name != extension_id:
                    raise ExtensionError(
                        f"directory name {child.name!r} must equal id "
                        f"{extension_id!r}")
                version = _check_version(data.get("version"))
                protocol = _check_protocol(data.get("protocol"))
                if protocol != MCP_TOOLSET_PROTOCOL:
                    raise ExtensionError(
                        f"incompatible protocol {protocol!r}; "
                        f"expected {MCP_TOOLSET_PROTOCOL!r}")
                enabled = data.get("enabled", False)
                if type(enabled) is not bool:
                    raise ExtensionError("enabled must be a boolean")
                descriptor = catalog.by_id(extension_id)
                if descriptor is None:
                    raise ExtensionError(
                        "no trusted descriptor with this id is installed")
                if descriptor.version != version:
                    raise ExtensionError(
                        f"version mismatch {version!r}; installed "
                        f"{descriptor.version!r}")
                if descriptor.protocol != protocol:
                    raise ExtensionError(
                        f"descriptor protocol mismatch {descriptor.protocol!r}")
                items.append(ExtensionSpec(
                    kind="mcp-toolset",
                    id=extension_id,
                    version=version,
                    protocol=protocol,
                    enabled=enabled,
                    source="plugin-manifest",
                    target=descriptor,
                ))
            except (OSError, UnicodeError, ValueError, TypeError,
                    ExtensionError) as exc:
                errors.append(f"{child.name}: {_safe_text(exc)}")
        self.diagnostics = tuple(errors)
        return tuple(items)



def _module_available(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ModuleNotFoundError, ValueError, AttributeError):
        return False


def _missing_dependencies(target: Any) -> tuple[str, ...]:
    if not isinstance(target, PluginManifest):
        return ()
    requires = target.raw.get("requires") or {}
    if not isinstance(requires, dict):
        return ("requires must be an object",)
    missing: list[str] = []
    modules = requires.get("python") or []
    if isinstance(modules, str):
        modules = [modules]
    if isinstance(modules, list):
        for name in modules:
            text = str(name or "").strip()
            if text and not _module_available(text):
                missing.append(text)
    # Match the legacy boot filter: any truthy ROS/SDK requirement is a
    # deployment gate, not only the literal boolean True.
    if requires.get("ros") and not _module_available("rclpy"):
        missing.append("ros:rclpy")
    if requires.get("sdk"):
        # No generic SDK probe exists.  Production manifests must add the real
        # python module to requires.python; the boolean stays a hard gate.
        missing.append("sdk")
    return tuple(missing)


def _load_unified_document(raw: str) -> dict:
    value = str(raw or "").strip()
    if not value:
        raise ExtensionError("extension profile is empty")
    if value.startswith("{"):
        try:
            data = json.loads(value)
        except ValueError as exc:
            raise ExtensionError(f"extension profile is not valid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise ExtensionError("extension profile top level must be an object")
        return data
    try:
        path = resolve_profile_path(value)
    except ProfileError as exc:
        raise ExtensionError(str(exc)) from exc
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise ExtensionError(f"extension profile is not readable: {exc}") from exc
    if size <= 0 or size > MAX_PROFILE_BYTES:
        raise ExtensionError(
            f"extension profile size {size} is outside (0, {MAX_PROFILE_BYTES}]")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise ExtensionError(f"extension profile is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ExtensionError("extension profile top level must be an object")
    return data


def _interval(value: Any) -> float:
    try:
        interval = float(value)
    except (TypeError, ValueError):
        interval = float("nan")
    if not (interval == interval and MIN_SAMPLE_INTERVAL_S <= interval
            <= MAX_SAMPLE_INTERVAL_S):
        raise ExtensionError(
            "sample_interval_s must be in "
            f"[{MIN_SAMPLE_INTERVAL_S:g}, {MAX_SAMPLE_INTERVAL_S:g}]")
    return interval


def managed_profile_document(data) -> tuple[dict | None, str | None]:
    """Return the public Profile fields and a structural error, if any.

    This is the maintenance view of an already parsed document.  It reuses
    the boot parser's profile/entry key sets and only keeps declared public
    fields, so unknown raw fields can never be echoed or resaved.  Candidate
    references, versions, duplicates and consumer constraints are deliberately
    *not* checked here: those stay visible with diagnostics in the management
    response instead of replacing the saved profile with a different one.
    """
    if not isinstance(data, dict):
        return None, "extension profile top level must be an object"
    extra = set(data) - _PROFILE_KEYS
    if extra:
        return None, f"unsupported profile keys {sorted(extra)}"
    schema = data.get("schema")
    if type(schema) is not int or schema != PROFILE_SCHEMA:
        return None, f"unsupported extension profile schema {schema!r}"
    entries = data.get("extensions")
    if not isinstance(entries, list):
        return None, "profile extensions must be a list"
    if len(entries) > MAX_EXTENSIONS:
        return None, f"profile has more than {MAX_EXTENSIONS} extensions"

    clean_entries = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            return None, f"extensions[{index}]: entry must be an object"
        extra = set(entry) - _ENTRY_KEYS
        if extra:
            return None, (
                f"extensions[{index}]: unsupported keys {sorted(extra)}")
        kind = entry.get("kind")
        if not isinstance(kind, str) or not kind.strip():
            return None, f"extensions[{index}]: kind must be a string"
        try:
            extension_id = _check_id(entry.get("id"))
        except ExtensionError as exc:
            return None, f"extensions[{index}]: {exc}"
        enabled = entry.get("enabled", True)
        if type(enabled) is not bool:
            return None, f"extensions[{index}]: enabled must be a boolean"
        item = {"kind": kind.strip(), "id": extension_id}
        if not enabled:
            item["enabled"] = False
        if "protocol" in entry:
            protocol = entry["protocol"]
            if not isinstance(protocol, str):
                return None, (
                    f"extensions[{index}]: protocol must be a string")
            item["protocol"] = protocol
        if "version" in entry:
            version = entry["version"]
            if isinstance(version, bool) or not isinstance(
                    version, (str, int, float)):
                return None, (
                    f"extensions[{index}]: version must be a string")
            # The boot parser compares str(version); keep an already accepted
            # numeric pin visible as a string instead of falling back.
            item["version"] = str(version)
        if "channel" in entry:
            channel = entry["channel"]
            if not isinstance(channel, str):
                return None, (
                    f"extensions[{index}]: channel must be a string")
            if channel.strip():
                item["channel"] = channel.strip()
        clean_entries.append(item)

    document = {"schema": PROFILE_SCHEMA, "extensions": clean_entries}
    if "sample_interval_s" in data:
        value = data["sample_interval_s"]
        if isinstance(value, bool):
            return None, "sample_interval_s must be a number"
        try:
            interval = float(value)
        except (TypeError, ValueError):
            return None, "sample_interval_s must be a number"
        if not math.isfinite(interval):
            return None, "sample_interval_s must be a number"
        document["sample_interval_s"] = interval
    return document, None


def load_managed_profile_document(path) -> tuple[dict | None, str | None]:
    """Read via the boot document loader, then keep only public Profile fields."""
    return managed_profile_document(_load_unified_document(str(path)))


def _block_fail_closed_kind(registry: ExtensionRegistry, kind: str,
                            reason: str) -> None:
    """A fail-closed kind with an unusable selection must not fall back.

    Applies to launch (execution ambiguity), MCP toolsets, device kinds
    (persistent registry ownership) and motion kinds (dispatch).  Telemetry,
    panel and human-input stay best-effort.
    """
    if kind in FAIL_CLOSED_KINDS:
        registry.block_kind(kind, reason)


# Device-chain spelling retained for callers that use the older helper name.
_block_launch_kind = _block_fail_closed_kind


def _block_all_fail_closed(registry: ExtensionRegistry, reason: str) -> None:
    for kind in sorted(FAIL_CLOSED_KINDS):
        registry.block_kind(kind, reason)


def _block_motion_kinds(registry: ExtensionRegistry, reason: str) -> None:
    """An unknown profile kind may hide a broken action/teleop entry."""
    for kind in sorted(MOTION_KINDS):
        registry.block_kind(kind, reason)


def _build_unified(registry: ExtensionRegistry, data: dict,
                   candidates: dict[tuple[str, str], ExtensionSpec]) -> None:
    extra = set(data) - _PROFILE_KEYS
    if extra:
        registry.add_diagnostic(f"unsupported profile keys {sorted(extra)}")
        _block_all_fail_closed(registry, "unified profile has unsupported keys")
        return
    if type(data.get("schema")) is not int or data.get("schema") != PROFILE_SCHEMA:
        registry.add_diagnostic(
            f"unsupported extension profile schema {data.get('schema')!r}")
        _block_all_fail_closed(registry, "unified profile schema is invalid")
        return
    if "sample_interval_s" in data:
        try:
            registry.sample_interval_s = _interval(data["sample_interval_s"])
        except ExtensionError as exc:
            registry.add_diagnostic(str(exc), shadow=True)

    entries = data.get("extensions")
    if not isinstance(entries, list):
        registry.add_diagnostic("profile extensions must be a list")
        _block_all_fail_closed(
            registry, "unified profile extensions is not a list")
        return
    if len(entries) > MAX_EXTENSIONS:
        registry.add_diagnostic(
            f"profile has more than {MAX_EXTENSIONS} extensions")
        _block_all_fail_closed(registry, "unified profile is too large")
        return

    seen: set[tuple[str, str]] = set()
    shadow_entries = 0
    for index, entry in enumerate(entries):
        label = f"extensions[{index}]"
        if not isinstance(entry, dict):
            registry.add_diagnostic(f"{label}: entry must be an object")
            _block_motion_kinds(registry, f"{label}: entry must be an object")
            continue
        kind = str(entry.get("kind") or "").strip()
        extension_id = str(entry.get("id") or "").strip()
        extra = set(entry) - _ENTRY_KEYS
        if extra:
            registry.add_diagnostic(
                f"{label}: unsupported keys {sorted(extra)}")
            _block_fail_closed_kind(
                registry, kind, f"{label}: unsupported keys {sorted(extra)}")
            continue
        if kind not in KIND_ORDER:
            registry.add_diagnostic(f"{label}: unknown extension kind {kind!r}")
            _block_motion_kinds(
                registry, f"{label}: unknown extension kind {kind!r}")
            continue
        if registry.is_blocked(kind):
            # A candidate conflict/invalid candidate blocked the whole kind
            # before profile selection; never make one ambiguous entry
            # selectable again through the profile.
            registry.add_diagnostic(
                f"{label}: {kind} is blocked: {registry.blocked_reason(kind)}")
            continue
        if kind == "shadow-watcher":
            if shadow_entries >= MAX_PLUGINS:
                registry.add_diagnostic(
                    f"{label}: profile has more than {MAX_PLUGINS} "
                    "shadow-watcher extensions", shadow=True)
                continue
            shadow_entries += 1
        if (not EXTENSION_ID_RE.match(extension_id)
                or extension_id in (".", "..")):
            registry.add_diagnostic(f"{label}: unsafe extension id {extension_id!r}")
            _block_fail_closed_kind(
                registry, kind, f"{label}: unsafe extension id")
            continue
        key = _key(kind, extension_id)
        if key in seen:
            registry.add_diagnostic(
                f"{label}: duplicate extension {kind}/{extension_id}")
            _block_fail_closed_kind(
                registry, kind,
                f"{label}: duplicate extension {kind}/{extension_id}")
            continue
        seen.add(key)
        # A candidate source may advertise a reserved family early; profile
        # selection still follows the production-wiring table, never a source's
        # own claim.  Launch and motion kinds are wired in this batch; the
        # remaining reserved kinds stay inventory-only.
        if kind not in WIRED_KINDS:
            registry.add_diagnostic(
                f"{kind}/{extension_id}: reserved but not wired extension",
                shadow=kind == "shadow-watcher")
            continue
        candidate = candidates.get(key)
        if candidate is None:
            registry.add_diagnostic(
                f"{kind}/{extension_id}: unknown extension",
                shadow=kind == "shadow-watcher")
            _block_fail_closed_kind(
                registry, kind, f"{kind}/{extension_id}: unknown extension")
            continue
        enabled = entry.get("enabled", True)
        if type(enabled) is not bool:
            registry.add_diagnostic(f"{label}: enabled must be a boolean")
            _block_fail_closed_kind(
                registry, kind, f"{label}: enabled must be a boolean")
            continue
        if "protocol" in entry and entry.get("protocol") != candidate.protocol:
            registry.add_diagnostic(
                f"{label}: incompatible protocol {entry.get('protocol')!r}; "
                f"expected {candidate.protocol!r}", shadow=kind == "shadow-watcher")
            _block_fail_closed_kind(
                registry, kind, f"{label}: incompatible protocol")
            continue
        if "version" in entry and str(entry.get("version")) != candidate.version:
            registry.add_diagnostic(
                f"{label}: version mismatch {entry.get('version')!r}; "
                f"installed {candidate.version!r}", shadow=kind == "shadow-watcher")
            _block_fail_closed_kind(
                registry, kind, f"{label}: version mismatch")
            continue
        channel = None
        if "channel" in entry:
            if kind != HUMAN_INPUT_KIND:
                reason = (
                    f"{label}: channel is only valid for {HUMAN_INPUT_KIND}")
                registry.add_diagnostic(reason)
                # A reserved host-granted field on a non-human-input entry is
                # an unusable declaration, not a hint to silently select the
                # built-in provider.  Fail-closed kinds must refuse instead.
                _block_fail_closed_kind(registry, kind, reason)
                continue
            channel = str(entry.get("channel") or "").strip()
            if channel and channel not in REAL_INPUT_CHANNELS:
                registry.add_diagnostic(
                    f"{label}: unsupported human-input channel {channel!r}; "
                    f"expected one of {sorted(REAL_INPUT_CHANNELS)}")
                continue
            channel = channel or None
        detail = ""
        if enabled:
            missing = _missing_dependencies(candidate.target)
            if missing:
                enabled = False
                detail = "missing dependency: " + ", ".join(missing)
                registry.add_diagnostic(
                    f"{label}: {candidate.kind}/{candidate.id}: {detail}",
                    shadow=kind == "shadow-watcher")
        try:
            registry.register(replace(
                candidate, enabled=enabled, source="unified-profile",
                detail=detail, channel=channel))
        except ExtensionError as exc:
            registry.add_diagnostic(f"{label}: {exc}", shadow=kind == "shadow-watcher")
            _block_fail_closed_kind(registry, kind, f"{label}: {exc}")
    for message in human_input_diagnostics(registry):
        registry.add_diagnostic("human-input: " + message)


class _MotionProviderCandidateSource:
    """Expose the shipped trusted action/teleop whitelist as candidates.

    The profile only names a ``kind`` + ``id`` from this table.  There is no
    module path, callable name, argv or params field, so a profile cannot load
    arbitrary code or hand a provider host context.  Missing/broken motion
    providers are a diagnostic; a unified profile selecting a motion kind then
    fails closed instead of reverting to the built-in identity policy.
    """

    name = "builtin:motion-provider"

    def __init__(self):
        self.diagnostics: tuple[str, ...] = ()

    def candidates(self) -> Iterable[ExtensionSpec]:
        try:
            from . import motion_providers
        except Exception as exc:  # noqa: BLE001 - optional host package
            self.diagnostics = (
                "motion provider catalog unavailable: "
                f"{type(exc).__name__}: {_safe_text(exc)}",)
            return ()
        try:
            return tuple(motion_providers.candidates())
        except Exception as exc:  # noqa: BLE001 - discovery must stay isolated
            self.diagnostics = (
                "motion provider catalog failed: "
                f"{type(exc).__name__}: {_safe_text(exc)}",)
            return ()


def build_registry(env=None, *, telemetry_root: Path | None = None,
                   shadow_root: Path | None = None,
                   panel_root: Path | None = None,
                   launch_provider_root: Path | None = None,
                   mcp_toolset_root: Path | None = None,
                   human_input_root: Path | None = None,
                   device_root: Path | None = None,
                   candidate_sources: Iterable[ExtensionCandidateSource] = (),
                   ) -> ExtensionRegistry:
    """Build the hybrid registry for boot or a read-only inventory call.

    No plugin module is imported and no worker is started.  A unified profile
    is authoritative even when it is malformed: the old profile is then *not*
    used as a silent fallback.  With the unified env unset, the legacy manifest
    and shadow-profile selections are registered unchanged; action/teleop keep
    their built-in identity providers.

    ``candidate_sources`` plug in trusted in-process families without touching
    per-kind selection below: candidates are validated, conflicts are
    diagnosed, and the unified profile remains the only switch.  Built-ins are
    collected with priority 100, so they keep precedence over added sources.
    """
    env = os.environ if env is None else env
    registry = ExtensionRegistry()
    catalog = ExtensionCandidateCatalog()

    for manifest in discover_telemetry_manifests(telemetry_root):
        try:
            candidate = _telemetry_candidate(manifest)
        except ExtensionError as exc:
            registry.add_diagnostic(f"telemetry/{manifest.name}: {exc}")
            continue
        if candidate is not None:
            catalog.add(candidate, origin="builtin:telemetry",
                        priority=BUILTIN_CANDIDATE_PRIORITY)

    shadow_specs, shadow_errors = discover_shadow_manifests(shadow_root)
    for error in shadow_errors:
        registry.add_diagnostic("shadow-watcher: " + error, shadow=True)
    for spec in shadow_specs:
        try:
            candidate = _shadow_candidate(spec)
        except ExtensionError as exc:
            registry.add_diagnostic(f"shadow-watcher/{spec.id}: {exc}", shadow=True)
            continue
        catalog.add(candidate, origin="builtin:shadow-watcher",
                    priority=BUILTIN_CANDIDATE_PRIORITY)

    catalog.add_source(_PanelCandidateSource(panel_root),
                       priority=BUILTIN_CANDIDATE_PRIORITY)
    catalog.add_source(_LaunchProviderCandidateSource(),
                       priority=BUILTIN_CANDIDATE_PRIORITY)
    # Bundled watcher/monitor provider packages are data-only examples and
    # always start disabled; a unified profile is the only way to select them.
    catalog.add_source(_LaunchProviderPackageSource(launch_provider_root),
                       priority=BUILTIN_CANDIDATE_PRIORITY)
    # MCP toolsets are data-only manifests naming a trusted in-process
    # descriptor.  The trusted catalog may statically import the plugin
    # package's explicit allowlist, but a manifest cannot name/execute code and
    # discovery starts no worker.
    catalog.add_source(_MCPToolsetCandidateSource(mcp_toolset_root),
                       priority=BUILTIN_CANDIDATE_PRIORITY)
    # Human-input aliases are data-only manifests; only the host-owned
    # operator_input channel may consume them.
    catalog.add_source(_HumanInputCandidateSource(human_input_root),
                       priority=BUILTIN_CANDIDATE_PRIORITY)
    # VLA/RAP device providers are data-only manifests; consumers still own
    # endpoint, credential, Describe and write validation.
    catalog.add_source(_DeviceProviderCandidateSource(device_root),
                       priority=BUILTIN_CANDIDATE_PRIORITY)
    # Action/teleop providers are pure in-process data adapters from the
    # shipped whitelist; the profile only names an ID.
    catalog.add_source(_MotionProviderCandidateSource(),
                       priority=BUILTIN_CANDIDATE_PRIORITY)
    for source in candidate_sources:
        catalog.add_source(source)
    for message in catalog.diagnostics:
        registry.add_diagnostic(message)
    # Duplicate/conflicting launch, MCP-toolset, device or motion candidates
    # are ambiguous.  Block the whole kind so the host cannot execute one,
    # select one descriptor, grant provider ownership, or dispatch motion from
    # an arbitrary declaration.
    for kind in catalog.conflicted_kinds:
        registry.block_kind(kind, "candidate conflict or invalid candidate")
    candidates = catalog.candidates()
    registry._candidates = tuple(candidates.values())

    raw = str(env.get(PROFILE_ENV) or "").strip()
    if raw:
        registry.profile_source = "unified"
        try:
            data = _load_unified_document(raw)
        except ExtensionError as exc:
            registry.add_diagnostic(str(exc), shadow=True)
            _block_all_fail_closed(registry, "unified profile is unreadable")
            return registry
        _build_unified(registry, data, candidates)
        return registry

    # Legacy/default path: every built-in telemetry/panel/watcher/monitor
    # keeps its existing meaning; action/teleop keep the built-in identity
    # provider.  A blocked fail-closed kind is not registered, so the host's
    # registry lookup fails closed instead of falling back.
    for candidate in candidates.values():
        if candidate.kind not in ("telemetry", "panel", "watcher", "monitor"):
            continue
        if candidate.kind in LAUNCH_KINDS and registry.is_blocked(candidate.kind):
            continue
        try:
            registry.register(candidate)
        except ExtensionError as exc:
            registry.add_diagnostic(f"{candidate.kind}/{candidate.id}: {exc}")

    try:
        from . import motion_providers
        for kind in motion_providers.MOTION_KINDS:
            if registry.is_blocked(kind):
                continue
            spec = registry.resolve(kind, motion_providers.BUILTIN_IDS[kind])
            if spec is None:
                registry.register(motion_providers.default_spec(kind))
    except Exception as exc:  # noqa: BLE001 - a broken motion catalog is visible
        registry.add_diagnostic(
            "motion-provider: default registration failed: "
            f"{type(exc).__name__}: {_safe_text(exc)}")

    legacy = load_legacy_shadow_profile(env, plugin_root=shadow_root)
    registry._legacy_shadow_profile = legacy
    if str(env.get("CEREBELLUM_SHADOW_WATCHER_PROFILE") or "").strip():
        registry.profile_source = "legacy"
        for spec in legacy.plugins:
            try:
                registry.register(replace(
                    _shadow_candidate(spec), source="legacy-shadow-profile"))
            except ExtensionError as exc:
                registry.add_diagnostic(
                    f"shadow-watcher/{spec.id}: {exc}", shadow=True)
        for error in legacy.errors:
            registry.add_diagnostic("shadow-watcher: " + error, shadow=True)
    return registry


def inventory(env=None, **kwargs) -> dict:
    """Convenience read-only inventory with no imports or background work."""
    return build_registry(env, **kwargs).inventory()


def profile_signature(profile) -> tuple:
    """Effective selection identity used only for pending/applied display.

    Optional protocol/version pins and a verbose sample interval are ignored
    when they cannot change what the consumers actually select.  This is not a
    concurrency guard: saves stay last-writer-wins.
    """
    entries = profile.get("extensions") if isinstance(profile, dict) else None
    if not isinstance(entries, list):
        entries = []
    items = []
    shadow_enabled = False
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        kind = str(entry.get("kind") or "").strip()
        extension_id = str(entry.get("id") or "").strip()
        enabled = entry.get("enabled", True)
        if type(enabled) is not bool:
            enabled = True
        channel = ""
        if kind == HUMAN_INPUT_KIND:
            channel = str(entry.get("channel") or "").strip()
        items.append((kind, extension_id.casefold(), enabled, channel))
        if kind == "shadow-watcher" and enabled:
            shadow_enabled = True
    interval = None
    if shadow_enabled:
        try:
            interval = float(profile.get(
                "sample_interval_s", DEFAULT_SAMPLE_INTERVAL_S))
        except (TypeError, ValueError, AttributeError):
            interval = DEFAULT_SAMPLE_INTERVAL_S
    return (tuple(sorted(items)), interval)


def profile_from_registry(registry: ExtensionRegistry) -> dict:
    """The boot-effective unified selection as an editable Profile document."""
    entries = []
    for spec in registry.specs():
        if spec.source != "unified-profile":
            continue
        if registry.is_blocked(spec.kind):
            # A blocked kind has no effective selection even when an earlier
            # entry was registered before the ambiguity was noticed.
            continue
        entry = {"kind": spec.kind, "id": spec.id}
        if not spec.enabled:
            entry["enabled"] = False
        if spec.channel:
            entry["channel"] = spec.channel
        entries.append(entry)
    return {
        "schema": PROFILE_SCHEMA,
        "extensions": entries,
        "sample_interval_s": registry.sample_interval_s,
    }


def legacy_profile_seed(registry: ExtensionRegistry) -> dict:
    """Lossless-enough migration seed for the legacy/default boot path.

    Only currently enabled selections are carried over.  Panel entries are
    included only when enabled because omitting ``panel`` means all off under
    a unified profile.  Watcher/monitor keep every built-in wire option; action
    and teleop keep their built-in identity provider.  Kinds the legacy boot
    never registered (VLA/RAP/MCP/human-input) stay unconfigured, so their
    existing user JSON is untouched.  Versions are not pinned.
    """
    entries = []
    for spec in registry.specs():
        if not spec.enabled or spec.kind not in WIRED_KINDS:
            continue
        if spec.kind in ("vla", "rap", "mcp-toolset", HUMAN_INPUT_KIND):
            continue
        if spec.kind == "telemetry":
            raw = getattr(spec.target, "raw", None)
            requires = raw.get("requires") if isinstance(raw, dict) else None
            if requires is not None and not isinstance(requires, dict):
                continue
            # Match the legacy host filter exactly: a truthy ROS/SDK
            # requirement kept the manifest installed but never started it.
            if isinstance(requires, dict) and (
                    requires.get("ros") or requires.get("sdk")):
                continue
        entry = {"kind": spec.kind, "id": spec.id}
        if spec.channel:
            entry["channel"] = spec.channel
        entries.append(entry)
    interval = (
        registry.shadow_profile().sample_interval_s
        if registry.profile_source == "legacy"
        else registry.sample_interval_s)
    return {
        "schema": PROFILE_SCHEMA,
        "extensions": entries,
        "sample_interval_s": float(interval),
    }


def _consumer_selection_diagnostics(registry: ExtensionRegistry) -> list[str]:
    """Check the real selection consumers, not just the profile parser."""
    diagnostics: list[str] = []
    try:
        from launch.providers.registry import ExtensionProviderLookup
    except Exception as exc:  # noqa: BLE001 - only needed for launch kinds
        lookup = None
        lookup_error = _safe_text(exc)
    else:
        lookup = ExtensionProviderLookup(registry)
        lookup_error = ""
    for kind in sorted(LAUNCH_KINDS):
        specs = registry.specs(kind)
        enabled = [spec for spec in specs if spec.enabled]
        if not enabled:
            # Omitted/unconfigured and explicitly disabled kinds are valid.
            continue
        if lookup is None:
            diagnostics.append(
                f"{kind}: launch provider lookup unavailable: {lookup_error}")
            continue
        for spec in enabled:
            base = _text(getattr(spec.target, "base", None)) or spec.id
            try:
                lookup.resolve(kind, base)
            except Exception as exc:  # noqa: BLE001 - reject before saving
                diagnostics.append(_safe_text(exc))
    try:
        from . import motion_providers
    except Exception as exc:  # noqa: BLE001 - only needed for motion kinds
        motion = None
        motion_error = _safe_text(exc)
    else:
        motion = motion_providers
        motion_error = ""
    for kind in sorted(MOTION_KINDS):
        specs = registry.specs(kind)
        if not specs or not any(spec.enabled for spec in specs):
            continue
        if motion is None:
            diagnostics.append(
                f"{kind}: motion provider lookup unavailable: {motion_error}")
            continue
        try:
            motion.resolve(registry, kind)
        except Exception as exc:  # noqa: BLE001 - reject before saving
            diagnostics.append(_safe_text(exc))
    for kind in sorted(DEVICE_KINDS):
        if not registry.specs(kind):
            continue
        try:
            from . import device_providers
            _selected, errors = device_providers.selected_providers(
                kind, registry=registry)
        except Exception as exc:  # noqa: BLE001
            diagnostics.append(
                f"{kind}: device provider lookup failed: {type(exc).__name__}")
            continue
        diagnostics.extend(_safe_text(error) for error in errors)
    return diagnostics


def validate_managed_profile(profile) -> tuple[str, ...]:
    """Dry-run one complete Profile through the boot parser and consumers.

    Returns sanitized diagnostics; an empty tuple means the exact bytes can be
    saved and will behave the same after a restart.  Diagnostics already
    present without any profile (broken bundled manifests, candidate source
    failures) are subtracted so they cannot block unrelated saves.
    """
    if not isinstance(profile, dict):
        return ("extension profile top level must be an object",)
    try:
        raw = json.dumps(profile, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        return (f"extension profile is not serializable: "
                f"{type(exc).__name__}",)
    baseline = Counter(
        _safe_text(item) for item in
        build_registry({}).inventory().get("diagnostics") or ())
    registry = build_registry({PROFILE_ENV: raw})
    diagnostics: list[str] = []
    for item in registry.inventory().get("diagnostics") or ():
        text = _safe_text(item)
        if baseline[text]:
            baseline[text] -= 1
            continue
        diagnostics.append(text)
    diagnostics.extend(_consumer_selection_diagnostics(registry))
    return tuple(dict.fromkeys(diagnostics))
