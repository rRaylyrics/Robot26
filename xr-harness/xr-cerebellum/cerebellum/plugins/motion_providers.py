"""Trusted motion-provider candidates: the ``action``/``teleop`` contract.

``action`` and ``teleop`` are production-wired kinds in the unified extension
vocabulary (:mod:`plugins.extensions`).  This module is the small, same-shaped
contribution path for them:

* candidates are ordinary :class:`plugins.extensions.ExtensionSpec` rows and
  are registered through the host ``ExtensionRegistry`` like any other kind —
  no second loader, no new env var, no change to ``build_registry`` assembly;
* the real host entry points resolve the provider through the registry's
  selection: ``domains.action_ops._action_execute_direct`` for ``action`` and
  ``client.runtime._teleop_start`` for ``teleop``;
* the unified profile only names a shipped ``kind`` + ``id``.  It cannot name a
  module, callable, file or argv: arbitrary third-party code is never imported
  or executed, and providers never receive robot handles or credentials.

Stable contract (kind / protocol / provider API / built-in IDs):

=============  =======================  ===============================================
kind           protocol                 provider API (duck-typed on ``spec.target``)
=============  =======================  ===============================================
``action``     ``action-policy-v1``     ``prepare_execution(request) -> dict``
``teleop``     ``teleop-mapping-v1``    ``adapt_mapping(config, *, platform_only)``
``action``     built-in id              ``action.builtin`` (identity policy)
``teleop``     built-in id              ``teleop.builtin`` (no-op adapter)
=============  =======================  ===============================================

The shipped trusted examples (selectable from a profile) are
``action.bounded-dt`` and ``teleop.gripper-safe``; both only return bounded,
host-revalidated override keys.

Both APIs are **pure**: plain data in, a small override dict out.  Providers
never receive robot handles, credentials, gateway tokens, sessions or RPC
clients.  The host re-validates and clamps every returned value and keeps
confirmation, locks, permissions, validation, idempotency, preemption/stop/
authority, ``Teleoperation`` creation and gateway ownership entirely on the
host side.

* ``action`` request view (read-only): ``action_id``, ``chunks`` (the proposed
  rows), ``from_record``, ``backend``, ``reason``, ``control_dt_s``,
  ``interpolation``, ``interpolation_mode``, ``max_steps``.  Allowed override
  keys: ``chunks``, ``control_dt_s``, ``interpolation``, ``interpolation_mode``,
  ``max_steps``.  A policy must be deterministic: the preview call and the
  later ``confirm=true`` call see the same view and must produce the same
  effective parameters, or what the operator confirmed and what runs would
  diverge.  For an explicitly selected (non-builtin) policy the host keeps a
  short-lived, bounded preview ticket (durable across a host restart): the
  first confirm must match the previewed provider view, effective
  chunks/parameters and policy id/version exactly, and the ticket is consumed
  before any actuator RPC.  Missing, expired or mismatched tickets fail closed;
  a completed confirm replays from the durable idempotency ledger (the policy
  id/version is also part of that fingerprint).  The same binding covers the
  overall ``motion_run(mode="action")`` budget preview: a policy that is
  changed or removed before the first confirmed round is rejected, while the
  built-in default keeps the historical API/wire shape and never needs a
  ticket.
* ``teleop`` config view (read-only, after the host's ``platform_only``
  adjustment): the RAP plan produced by ``cerebellum_robot.rap_control.plan``.
  Allowed override keys: ``reverse_gripper``, ``grippers`` (per arm; the host
  only accepts *disabling* a mapping the host enabled), ``gripper_ranges`` and
  ``gripper_source_ranges`` (per arm; the host clamps them inside the
  device-derived ranges).  Device addresses, input/output arm ids, ``guiding``,
  roles, rate/timing and step limits are not overridable — an attempt is a
  refusal, not a silent drop.

Selection is fail-closed: with nothing selected the built-in keeps the exact
historical behaviour; exactly one enabled provider is used; more than one
enabled provider without an explicit single selection is a refusal — never
last-write-wins; an explicitly disabled selection, a blocked profile and a
malformed, rejecting or failing provider are refusals, never a silent fallback.
"""
from __future__ import annotations

from dataclasses import dataclass

from .extensions import (
    ACTION_POLICY_PROTOCOL,
    TELEOP_MAPPING_PROTOCOL,
    ExtensionSpec,
)

#: Motion kinds contributed here (production-wired in the unified vocabulary).
MOTION_KINDS = ("action", "teleop")

#: Protocol strings — the stable wire contract between host and provider.
MOTION_PROTOCOLS = {
    "action": ACTION_POLICY_PROTOCOL,
    "teleop": TELEOP_MAPPING_PROTOCOL,
}

#: Stable IDs of the built-in (default) providers.
BUILTIN_IDS = {"action": "action.builtin", "teleop": "teleop.builtin"}

#: Whitelisted override keys per kind; anything else a provider returns is a
#: refusal.  Values are re-validated and clamped by the host entry point.
PROVIDER_KEYS = {
    "action": frozenset({"chunks", "control_dt_s", "interpolation",
                         "interpolation_mode", "max_steps"}),
    "teleop": frozenset({"reverse_gripper", "grippers", "gripper_ranges",
                         "gripper_source_ranges"}),
}
_PROVIDER_METHODS = {"action": "prepare_execution", "teleop": "adapt_mapping"}


class MotionProviderError(RuntimeError):
    """Provider selection or provider failure; the host must fail closed."""


@dataclass(frozen=True)
class BuiltinActionPolicy:
    """Identity policy: the historical request reaches the host unchanged."""

    def prepare_execution(self, request):
        return {}


@dataclass(frozen=True)
class BuiltinTeleopAdapter:
    """No-op adapter: the host-generated RAP mapping is used exactly as planned."""

    def adapt_mapping(self, config, *, platform_only=False):
        return {}


BUILTIN_PROVIDERS = {
    "action": BuiltinActionPolicy(),
    "teleop": BuiltinTeleopAdapter(),
}


@dataclass(frozen=True)
class BoundedActionPolicy:
    """Trusted example: never speed up playback and cap request step budget.

    This is intentionally a policy that only *tightens* host-validated
    parameters.  It never rewrites chunks, so it cannot invent a trajectory;
    a request with more rows than ``max_steps_cap`` still fails the host's own
    ``too_many_steps`` validation instead of being silently truncated.
    """

    min_control_dt_s: float = 0.05
    max_steps_cap: int = 64

    def prepare_execution(self, request):
        overrides = {}
        try:
            control_dt_s = float(request.get("control_dt_s") or 0.0)
        except (TypeError, ValueError):
            control_dt_s = 0.0
        if control_dt_s < self.min_control_dt_s:
            overrides["control_dt_s"] = self.min_control_dt_s
        max_steps = request.get("max_steps")
        try:
            current = int(max_steps) if max_steps is not None else None
        except (TypeError, ValueError):
            current = None
        if current is None or current > self.max_steps_cap:
            overrides["max_steps"] = self.max_steps_cap
        return overrides


@dataclass(frozen=True)
class GripperSafeTeleopAdapter:
    """Trusted example: disable extra gripper mappings and narrow their range.

    All returned values stay inside the host's whitelist.  The host still
    clamps ``gripper_ranges`` against the device-derived ranges and only
    accepts *disabling* a mapping it enabled; addresses, arms, ``guiding`` and
    timing are never touched.
    """

    low: float = 0.2
    high: float = 0.8

    def adapt_mapping(self, config, *, platform_only=False):
        overrides = {}
        grippers = list(config.get("grippers") or [])
        if len(grippers) > 1 and any(bool(item) for item in grippers[1:]):
            overrides["grippers"] = (
                [bool(grippers[0])] + [False] * (len(grippers) - 1))
        ranges = list(config.get("gripper_ranges") or [])
        narrowed = []
        changed = False
        for limits in ranges:
            try:
                low, high = float(limits[0]), float(limits[1])
            except (TypeError, ValueError, IndexError, OverflowError):
                return overrides
            narrowed_low = max(low, self.low)
            narrowed_high = min(high, self.high)
            if narrowed_low < narrowed_high:
                narrowed.append([narrowed_low, narrowed_high])
                changed = changed or (
                    narrowed_low != low or narrowed_high != high)
            else:
                narrowed.append([low, high])
        if changed:
            overrides["gripper_ranges"] = narrowed
        return overrides


#: Shipped trusted whitelist.  Profile entries may only name one of these IDs;
#: there is deliberately no path/module/callable/params escape hatch.
TRUSTED_PROVIDER_CATALOG = {
    "action": {
        "action.bounded-dt": BoundedActionPolicy(),
    },
    "teleop": {
        "teleop.gripper-safe": GripperSafeTeleopAdapter(),
    },
}


def _check_kind(kind):
    if kind not in MOTION_KINDS:
        raise MotionProviderError(f"unknown motion provider kind {kind!r}")
    return kind


def _provider_method(provider, kind):
    method = getattr(provider, _PROVIDER_METHODS[kind], None)
    if not callable(method):
        raise MotionProviderError(
            f"{kind} provider has no callable {_PROVIDER_METHODS[kind]!r} API")
    return method


def default_spec(kind):
    """The built-in provider as the same-shaped registry candidate."""
    _check_kind(kind)
    return ExtensionSpec(
        kind=kind,
        id=BUILTIN_IDS[kind],
        version="1",
        protocol=MOTION_PROTOCOLS[kind],
        enabled=True,
        source="builtin",
        target=BUILTIN_PROVIDERS[kind],
        detail="built-in default; identical historical behaviour")


def trusted_spec(kind, provider_id):
    """Build the shipped trusted candidate for one whitelisted id."""
    _check_kind(kind)
    provider = TRUSTED_PROVIDER_CATALOG[kind].get(provider_id)
    if provider is None:
        raise MotionProviderError(
            f"unknown trusted {kind} provider {provider_id!r}")
    return trusted_candidate(
        kind, provider=provider, extension_id=provider_id, version="1",
        detail="shipped trusted example; bounded overrides only")


def candidates(kind=None):
    """Trusted candidate catalog: built-ins plus the shipped example IDs.

    The unified profile can select any of these IDs.  No candidate carries an
    import path or callable name, so a profile cannot ask the host to load
    arbitrary Python.
    """
    kinds = MOTION_KINDS if kind is None else (_check_kind(kind),)
    items = []
    for item in kinds:
        items.append(default_spec(item))
        for provider_id in sorted(TRUSTED_PROVIDER_CATALOG[item]):
            items.append(trusted_spec(item, provider_id))
    return tuple(items)


def trusted_candidate(kind, *, provider, extension_id, version, detail=""):
    """Build a registry-ready spec for a new trusted motion provider.

    Registration still goes through ``ExtensionRegistry.register`` like any
    other kind: no second loader, no new env var, no assembly change.  This is
    an in-process API for trusted code/tests; a unified profile can never call
    it or name an arbitrary target.
    """
    _check_kind(kind)
    _provider_method(provider, kind)
    return ExtensionSpec(
        kind=kind,
        id=extension_id,
        version=version,
        protocol=MOTION_PROTOCOLS[kind],
        enabled=True,
        source="trusted-motion-provider",
        target=provider,
        detail=detail)


def _enabled_specs(registry, kind):
    """All specs plus enabled specs; old fakes may only expose selected()."""
    try:
        all_getter = getattr(registry, "specs", None)
        selected_getter = getattr(registry, "selected", None)
        if callable(all_getter):
            specs = tuple(all_getter(kind))
        elif callable(selected_getter):
            specs = tuple(selected_getter(kind))
        else:
            raise TypeError("registry has no specs()/selected() lookup")
        if callable(selected_getter):
            enabled = tuple(selected_getter(kind))
        else:
            enabled = tuple(item for item in specs if item.enabled)
    except Exception as exc:  # noqa: BLE001 - a broken registry fails closed
        raise MotionProviderError(
            f"registry selection for {kind} failed: "
            f"{type(exc).__name__}: {exc}") from exc
    return specs, enabled


def resolve(registry, kind):
    """Resolve ``(spec, provider, selected)`` for one motion kind.

    * ``registry`` may be ``None`` (host not wired / no registry): the
      built-in default keeps the historical behaviour.
    * no spec at all means the kind was not configured -> built-in;
    * exactly one enabled spec is selected and used;
    * more than one enabled spec is a :class:`MotionProviderError` — never a
      silent last-write-wins;
    * a spec that exists but is disabled/blocked is an explicit refusal, never
      a fallback to built-in;
    * a spec with the wrong protocol, or a provider without the contract
      API on ``spec.target``, is a refusal as well.
    """
    _check_kind(kind)
    if registry is None:
        return default_spec(kind), BUILTIN_PROVIDERS[kind], False
    blocked_getter = getattr(registry, "blocked_reason", None)
    if callable(blocked_getter):
        try:
            blocked = blocked_getter(kind)
        except Exception as exc:  # noqa: BLE001 - cannot prove unblocked
            raise MotionProviderError(
                f"registry block state for {kind} failed: "
                f"{type(exc).__name__}: {exc}") from exc
        if blocked:
            raise MotionProviderError(
                f"{kind} provider selection is blocked: {blocked}")
    specs, enabled = _enabled_specs(registry, kind)
    if not specs:
        return default_spec(kind), BUILTIN_PROVIDERS[kind], False
    if len(enabled) > 1:
        raise MotionProviderError(
            "multiple enabled " + kind + " providers without an explicit "
            "selection: " + ", ".join(sorted(item.id for item in enabled)))
    if not enabled:
        configured = ", ".join(sorted(item.id for item in specs)) or "unknown"
        raise MotionProviderError(
            f"{kind} provider selection is explicitly disabled: {configured}")
    spec = enabled[0]
    if spec.protocol != MOTION_PROTOCOLS[kind]:
        raise MotionProviderError(
            f"{kind} provider {spec.id!r} declares protocol "
            f"{spec.protocol!r}; expected {MOTION_PROTOCOLS[kind]!r}")
    if spec.id == BUILTIN_IDS[kind]:
        # Explicitly selecting the built-in is the historical identity path;
        # it has no ticket, but a disabled/duplicate built-in above still
        # fails closed.
        return spec, BUILTIN_PROVIDERS[kind], False
    provider = spec.target
    _provider_method(provider, kind)
    return spec, provider, True


def invoke_provider(spec, provider, kind, *args, **kwargs):
    """Call the provider and check the shape of its override dict.

    Any provider exception, a non-dict return, or keys outside the kind's
    whitelist is a :class:`MotionProviderError` — the host fails closed and
    never silently drops what the provider tried to change.
    """
    _check_kind(kind)
    method = _provider_method(provider, kind)
    try:
        overrides = method(*args, **kwargs)
    except MotionProviderError:
        raise
    except Exception as exc:  # noqa: BLE001 - a failing provider fails closed
        raise MotionProviderError(
            f"{kind} provider {spec.id!r} failed: "
            f"{type(exc).__name__}: {exc}") from exc
    if overrides is None:
        return {}
    if not isinstance(overrides, dict):
        raise MotionProviderError(
            f"{kind} provider {spec.id!r} must return an override dict")
    extra = sorted(set(overrides) - set(PROVIDER_KEYS[kind]))
    if extra:
        raise MotionProviderError(
            f"{kind} provider {spec.id!r} returned unsupported keys {extra}; "
            f"allowed: {sorted(PROVIDER_KEYS[kind])}")
    return overrides
