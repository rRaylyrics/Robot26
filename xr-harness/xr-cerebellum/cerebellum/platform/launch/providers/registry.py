# -*- coding: utf-8 -*-
"""Bridge the unified extension registry to the launch provider catalog.

The extension registry owns *selection* (which watcher/monitor profile is
enabled); this adapter enforces the production rules at the argv boundary:

* no unified watcher/monitor entries -> fall back to the shipped built-ins;
* an explicitly disabled entry -> fail closed, never fall back;
* a profile that configured the kind but does not select the requested id ->
  fail closed (ambiguous);
* duplicate/conflicting candidates -> the registry has already blocked the
  kind, and this adapter refuses it;
* a ``DelegatedProvider`` is validated and rendered by the host against the
  built-in runner.  Arbitrary callables are rejected so an extension can never
  receive the host context directly.
"""
from __future__ import annotations

from . import BUILTIN_PROVIDER_CATALOG, LaunchProvider
from .variants import DelegatedProvider, delegated_launch_provider


class ExtensionProviderLookup:
    """Read-only provider lookup over ``plugins.extensions.ExtensionRegistry``."""

    def __init__(self, registry):
        self.registry = registry

    def _blocked_reason(self, kind: str):
        getter = getattr(self.registry, "blocked_reason", None)
        return getter(kind) if callable(getter) else None

    def resolve(self, kind, provider_id):
        kind = str(kind or "").strip().lower()
        provider_id = str(provider_id or "").strip().lower()
        if kind not in BUILTIN_PROVIDER_CATALOG:
            raise ValueError("未知 launch provider kind：" + repr(kind))
        blocked = self._blocked_reason(kind)
        if blocked:
            raise ValueError(
                f"extension profile blocked {kind}: {blocked}")

        spec = self.registry.resolve(kind, provider_id)
        specs = tuple(self.registry.specs(kind))
        variants = tuple(
            item for item in specs
            if item.enabled and isinstance(item.target, DelegatedProvider)
            and str(item.target.base or "").strip().lower() == provider_id)

        if spec is not None and variants:
            raise ValueError(
                f"{kind}/{provider_id}: ambiguous selection; profile contains "
                "both the built-in entry and a delegated variant")
        if spec is None:
            # No unified entry for this kind at all = unconfigured; the host is
            # allowed to use the shipped built-in.  If the kind *is* configured
            # but this id is absent, refuse: a partial profile must not silently
            # execute a different implementation.
            if not specs:
                return None
            if len(variants) == 1:
                spec = variants[0]
            elif len(variants) > 1:
                raise ValueError(
                    f"{kind}/{provider_id}: ambiguous selection; more than one "
                    "enabled variant delegates to this base")
            else:
                raise ValueError(
                    f"{kind}/{provider_id}: unified profile does not select "
                    "this provider")

        if not spec.enabled:
            raise ValueError(
                f"{kind}/{provider_id}: extension is explicitly disabled")

        target = spec.target
        if isinstance(target, DelegatedProvider):
            return delegated_launch_provider(target)
        if isinstance(target, LaunchProvider):
            # Only the shipped callable is executable.  A candidate source can
            # construct LaunchProvider objects too, so verify identity against
            # the built-in table instead of trusting the dataclass shape.
            canonical = BUILTIN_PROVIDER_CATALOG[kind].get(target.id)
            if canonical is None or canonical.target is not target.target:
                raise ValueError(
                    f"{kind}/{provider_id}: untrusted LaunchProvider target; "
                    "only BUILTIN_PROVIDER_CATALOG builders may run")
            return canonical
        raise ValueError(
            f"{kind}/{provider_id}: unsupported extension target "
            f"{type(target).__name__}; refusing to hand host context to it")


__all__ = ["ExtensionProviderLookup"]
