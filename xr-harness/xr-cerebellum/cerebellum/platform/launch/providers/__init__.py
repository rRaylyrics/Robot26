# -*- coding: utf-8 -*-
"""Trusted launch provider catalog and injectable lookup.

The host chooses *which* provider by run admission, then this module resolves
``kind + id`` to a trusted builder.  A builder receives only an explicit
context dataclass and returns argv (or ``None`` for a deliberate no-process
mode).  It never receives the server module, arbitrary globals, subprocess
handles, device-write capabilities, or permission to widen the run's admission.

Two stable bridge points exist for the unified plugin assembly:

* ``builtin_provider_catalog()`` — the shipped watcher/monitor catalog;
* ``resolve_launch_provider(kind, id, lookup=...)`` — an injectable lookup.
  The object may expose ``resolve(kind, id)`` or be a callable; its result may
  be a :class:`LaunchProvider`, an object with a callable ``.target`` (the
  shape of ``plugins.extensions.ExtensionRegistry.resolve(kind, id)``), or the
  target callable itself.

A lookup that *claims* an id but yields no callable target raises instead of
silently falling back to a built-in: a half-registered replacement must never
run the old implementation by accident.
"""
from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Callable, Mapping, Protocol, runtime_checkable

from .monitor import BUILTIN_MONITOR_PROVIDERS
from .watcher import BUILTIN_WATCHER_PROVIDERS

ProviderTarget = Callable[[Any], list[str] | None]


@dataclass(frozen=True)
class LaunchProvider:
    """One trusted launch adapter: kind + id + argv builder."""

    kind: str
    id: str
    target: ProviderTarget
    source: str = "builtin"

    def build(self, context: Any) -> list[str] | None:
        return self.target(context)


@runtime_checkable
class ProviderLookup(Protocol):
    """Minimal lookup contract; the unified registry can adapt to this shape."""

    def resolve(self, kind: str, provider_id: str) -> Any:
        ...


def _providers(kind, builders):
    return MappingProxyType({
        provider_id: LaunchProvider(kind=kind, id=provider_id, target=target)
        for provider_id, target in builders.items()
    })


BUILTIN_PROVIDER_CATALOG: Mapping[str, Mapping[str, LaunchProvider]] = MappingProxyType({
    "watcher": _providers("watcher", BUILTIN_WATCHER_PROVIDERS),
    "monitor": _providers("monitor", BUILTIN_MONITOR_PROVIDERS),
})

KINDS = tuple(BUILTIN_PROVIDER_CATALOG)


def _normalize(kind, provider_id):
    kind = str(kind or "").strip().lower()
    provider_id = str(provider_id or "").strip().lower()
    if kind not in BUILTIN_PROVIDER_CATALOG:
        raise ValueError(
            "未知 launch provider kind：" + repr(kind)
            + "；可选：" + ", ".join(KINDS))
    return kind, provider_id


def builtin_provider_catalog() -> dict[str, dict[str, LaunchProvider]]:
    """Return a shallow, read-only-safe copy of the shipped catalog."""
    return {kind: dict(entries) for kind, entries in BUILTIN_PROVIDER_CATALOG.items()}


def resolve_builtin_provider(kind, provider_id) -> LaunchProvider | None:
    kind, provider_id = _normalize(kind, provider_id)
    return BUILTIN_PROVIDER_CATALOG[kind].get(provider_id)


def _coerce_lookup_result(kind, provider_id, value):
    if value is None:
        return None
    if isinstance(value, LaunchProvider):
        return value
    target = getattr(value, "target", None)
    if callable(target):
        return LaunchProvider(kind=kind, id=provider_id, target=target,
                              source="lookup")
    if callable(value):
        return LaunchProvider(kind=kind, id=provider_id, target=value,
                              source="lookup")
    raise ValueError(
        "launch provider lookup 命中了 " + kind + "/" + provider_id
        + "，但结果既无 .target 也不是可调用对象：" + repr(type(value)))


def resolve_launch_provider(kind, provider_id, lookup=None) -> LaunchProvider:
    """Resolve one provider, preferring an injected lookup over built-ins.

    ``lookup=None`` is the production path: only the shipped trusted catalog is
    consulted.  Injection is explicit (tests, later unified registry); there is
    no environment-variable or implicit import-side-effect registration.
    """
    kind, provider_id = _normalize(kind, provider_id)
    if not provider_id:
        raise ValueError("launch provider id 不能为空（kind=" + kind + "）")
    if lookup is not None:
        raw = lookup.resolve(kind, provider_id) if hasattr(lookup, "resolve") \
            else lookup(kind, provider_id)
        provider = _coerce_lookup_result(kind, provider_id, raw)
        if provider is not None:
            return provider
    provider = BUILTIN_PROVIDER_CATALOG[kind].get(provider_id)
    if provider is None:
        raise ValueError(
            "未知 " + kind + " launch provider：" + provider_id
            + "；内置可选：" + ", ".join(sorted(BUILTIN_PROVIDER_CATALOG[kind])))
    return provider


def provider_target(kind, provider_id, lookup=None) -> ProviderTarget:
    """Bridge helper: return only the builder (never a spec/extension object)."""
    return resolve_launch_provider(kind, provider_id, lookup=lookup).target


__all__ = [
    "BUILTIN_PROVIDER_CATALOG", "KINDS", "LaunchProvider", "ProviderLookup",
    "builtin_provider_catalog", "provider_target", "resolve_builtin_provider",
    "resolve_launch_provider",
]
