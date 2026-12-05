"""Resolve one registered RAP target into a stable, read-only snapshot.

This module is deliberately independent of the platform server, run loop and
global selection. Callers pass an explicit machine ID and the current registry.
Resolution pins the freshly discovered profile or a caller-provided resident profile.

No Home, VLA, bimanual or trajectory assumptions are made.  Native capability
trees are preserved verbatim inside ``profile['descriptor']['native_view']``.
"""
from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from urllib.parse import urlsplit, urlunsplit

from .system0_registry import fetch_descriptor as _default_fetch_descriptor

__all__ = [
    "RegisteredTarget",
    "RegisteredTargetError",
    "resolve_registered_target",
    "public_target",
    "public_pin",
]


class RegisteredTargetError(Exception):
    """Stable resolver failure with an HTTP-ready status/code/message."""

    def __init__(self, status: int, code: str, message: str):
        self.status = int(status)
        self.code = str(code)
        self.message = str(message)
        super().__init__(self.message)

    def to_dict(self) -> dict:
        return {"ok": False, "code": self.code, "error": self.message}


@dataclass(frozen=True)
class RegisteredTarget:
    machine_id: str
    runtime_id: str
    connection: Mapping
    profile: Mapping
    endpoints: Mapping
    pin: Mapping

    def profile_copy(self):
        from .run_source import _plain
        return _plain(self.profile)


def _freeze(value):
    """Recursively replace mutable containers with read-only equivalents."""
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(_freeze(item) for item in value)
    return value


def _public_rap_addr(value) -> str:
    """Drop userinfo/query/fragment from an address before public exposure."""
    text = str(value or "").strip()
    if not text:
        return ""
    if "://" not in text:
        return text.rsplit("@", 1)[-1].split("?", 1)[0].split("#", 1)[0]
    parts = urlsplit(text)
    netloc = parts.netloc.rsplit("@", 1)[-1]
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def _descriptor(profile: Mapping) -> Mapping:
    descriptor = profile.get("descriptor") if isinstance(profile, Mapping) else None
    return descriptor if isinstance(descriptor, Mapping) else {}


def _capability_count(descriptor: Mapping) -> int:
    capabilities = descriptor.get("rap_capabilities")
    if isinstance(capabilities, (list, tuple)):
        return len(capabilities)
    legacy = descriptor.get("capabilities")
    return len(legacy) if isinstance(legacy, Mapping) else 0


def _home_declared(descriptor: Mapping) -> bool:
    if bool((descriptor.get("capabilities") or {}).get("joint_zero_available")):
        return True
    for cap in descriptor.get("rap_capabilities") or ():
        if not isinstance(cap, Mapping):
            continue
        definition = cap.get("definition") or {}
        if (cap.get("capability") == "return_home"
                and isinstance(definition, Mapping)
                and definition.get("kind") == "action"):
            return True
    return False


def _provider_fingerprint(registry, machine_id: str) -> str | None:
    try:
        owned = getattr(registry, "is_provider_owned", None)
        marker = getattr(registry, "provider_selection_marker", None)
        if not (callable(owned) and callable(marker) and owned(machine_id)):
            return None
        value = marker(machine_id)
        if isinstance(value, Mapping):
            candidate = value.get("fingerprint")
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
    except Exception:  # noqa: BLE001 - marker is optional metadata
        return None
    return None


def resolve_registered_target(
        registry, machine_id, *, fetch_descriptor=_default_fetch_descriptor,
        expected_address=None, cached_profile=None,
) -> RegisteredTarget:
    """Resolve exactly one registered target; never reads global selection.

    ``registry`` is the existing ``data_sources.system0_registry.Registry`` (or
    a compatible test double).  ``fetch_descriptor`` is injected for tests only.
    """
    if not isinstance(machine_id, str):
        raise RegisteredTargetError(
            400, "invalid_machine_id", "machine_id must be a non-empty string")
    target_id = machine_id.strip()
    if not target_id:
        raise RegisteredTargetError(
            400, "invalid_machine_id", "machine_id must be a non-empty string")

    connections = getattr(registry, "connections", None)
    if not isinstance(connections, Mapping):
        raise RegisteredTargetError(
            503, "source_unavailable", "registered target source is unavailable")
    if target_id not in connections:
        raise RegisteredTargetError(
            404, "unknown_machine_id", f"unregistered RAP machine_id: {target_id}")

    raw_connection = connections[target_id]
    if not isinstance(raw_connection, Mapping):
        raise RegisteredTargetError(
            503, "source_unavailable", "registered target connection is invalid")
    connection = copy.deepcopy(dict(raw_connection))

    motion_addr = connection.get("motion_addr")
    if not isinstance(motion_addr, str) or not motion_addr.strip():
        raise RegisteredTargetError(
            503, "source_unavailable", "registered target has no motion address")
    motion_addr = motion_addr.strip()
    if expected_address is not None and motion_addr != expected_address:
        raise RegisteredTargetError(
            409, "target_changed", "Registered RAP endpoint changed")

    if cached_profile is not None:
        if (not isinstance(cached_profile, Mapping)
                or (cached_profile.get("connection") or {}).get("motion_addr") != motion_addr
                or cached_profile.get("discovery_error")):
            raise RegisteredTargetError(
                409, "target_changed", "Cached RAP profile no longer matches the endpoint")
        profile = cached_profile
    else:
        try:
            profile = registry.probe(connection, fetch_descriptor)
        except Exception as exc:  # noqa: BLE001 - map discovery failure to 503
            raise RegisteredTargetError(
                503, "source_unavailable",
                f"{target_id} Describe unavailable ({type(exc).__name__})") from exc
    if not isinstance(profile, Mapping):
        raise RegisteredTargetError(
            503, "source_unavailable", "Describe returned no target profile")
    profile = copy.deepcopy(dict(profile))
    descriptor = _descriptor(profile)
    if not descriptor:
        raise RegisteredTargetError(
            503, "source_unavailable", "Describe returned no native descriptor")

    runtime_id = descriptor.get("runtime_id")
    if not isinstance(runtime_id, str) or not runtime_id.strip():
        raise RegisteredTargetError(
            503, "source_unavailable", "Describe returned no runtime_id")

    endpoints = {"rap_addr": motion_addr}
    media = connection.get("media_stream_base")
    if not isinstance(media, str) or not media.strip():
        declared = descriptor.get("media")
        media = declared.get("stream_base") if isinstance(declared, Mapping) else ""
    if isinstance(media, str) and media.strip():
        endpoints["media"] = media.strip()

    fingerprint = _provider_fingerprint(registry, target_id)
    pin = {
        "machine_id": target_id,
        "runtime_id": runtime_id,
        "rap_addr": _public_rap_addr(motion_addr),
        "source_epoch": None,
    }
    if fingerprint:
        pin["provider_fingerprint"] = fingerprint

    return RegisteredTarget(
        machine_id=target_id,
        runtime_id=runtime_id,
        connection=_freeze(connection),
        profile=_freeze(profile),
        endpoints=_freeze(endpoints),
        pin=_freeze(pin),
    )


def public_target(target: RegisteredTarget) -> dict:
    """Return a fresh JSON-safe whitelist; never exposes the private connection."""
    descriptor = _descriptor(target.profile)
    return {
        "machine_id": target.machine_id,
        "runtime_id": target.runtime_id,
        "rap_addr": _public_rap_addr(target.endpoints.get("rap_addr")),
        "kind": descriptor.get("kind"),
        "media_declared": bool(target.endpoints.get("media")) or any(
            isinstance(camera, Mapping)
            and any(isinstance(camera.get(field), str) and camera[field].strip()
                    for field in ("whep_url", "mjpeg_url"))
            for camera in descriptor.get("cameras") or ()),
        "capabilities_count": _capability_count(descriptor),
        "home_declared": _home_declared(descriptor),
    }


def public_pin(target: RegisteredTarget) -> dict:
    """Return a fresh JSON-safe pin projection with no private connection data."""
    result = {
        "machine_id": target.machine_id,
        "runtime_id": target.runtime_id,
        "rap_addr": _public_rap_addr(target.pin.get("rap_addr")),
        "source_epoch": target.pin.get("source_epoch"),
    }
    fingerprint = target.pin.get("provider_fingerprint")
    if isinstance(fingerprint, str) and fingerprint:
        result["provider_fingerprint"] = fingerprint
    return result
