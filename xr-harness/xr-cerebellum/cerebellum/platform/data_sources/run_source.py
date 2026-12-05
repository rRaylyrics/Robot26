"""Immutable execution source held by one active run, never a next-task choice.

This private source is published/cleared with the active task under the host's
state lock. Readers take one object reference, without recursively taking that
non-reentrant lock. Public APIs expose only ``public_target``.
"""
from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType


def _freeze(value):
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    return copy.deepcopy(value)


def _plain(value):
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_plain(item) for item in value]
    return copy.deepcopy(value)


@dataclass(frozen=True)
class DeviceSource:
    """Frozen device facts, without inventing a task identity for idle reads."""
    machine_id: str
    motion_addr: str
    media_stream_base: str
    profile: Mapping

    @classmethod
    def capture(cls, *, machine_id, motion_addr, media_stream_base, profile):
        if not str(machine_id or "").strip():
            raise ValueError("device source requires machine identity")
        address = str(motion_addr or "").strip()
        if not address:
            raise ValueError("no selected RAP execution endpoint")
        return cls(str(machine_id), address, str(media_stream_base or ""), _freeze(profile))

    def profile_copy(self):
        return _plain(self.profile)

    def control_profile(self):
        profile = self.profile_copy()
        profile["id"] = self.machine_id
        profile["connection"] = {**(profile.get("connection") or {}),
                                 "motion_addr": self.motion_addr}
        return profile

    def public_target(self):
        # No endpoint or profile: they may contain deployment credentials.
        return {"machine_id": self.machine_id,
                "runtime_id": (self.profile.get("descriptor") or {}).get("runtime_id")}

    def operation_record(self):
        """Private continuation scope; never accept this record from JSON."""
        from .registered_targets import _public_rap_addr
        descriptor = self.profile.get("descriptor") or {}
        native = descriptor.get("native_view") or {}
        if str(native.get("protocol_version")) == "3":
            if native.get("runtime_id") != descriptor.get("runtime_id"):
                raise ValueError("native descriptor runtime differs from execution source")
            # Desktop's compatibility projection cannot carry V3 binding
            # digests. Pin the preserved native tree, as the Write endpoint does.
            capabilities = native.get("capabilities") or ()
        else:
            capabilities = descriptor.get("rap_capabilities") or ()
        return {"machine_id": self.machine_id,
                "pin": {"machine_id": self.machine_id,
                        "runtime_id": self.public_target()["runtime_id"],
                        "rap_addr": _public_rap_addr(self.motion_addr),
                        "source_epoch": None},
                "connection": {"id": self.machine_id, "motion_addr": self.motion_addr},
                "bindings": [{"instance_id": cap.get("instance_id"),
                              "capability": cap.get("capability"),
                              "binding_digest": cap["binding_digest"]}
                             for cap in capabilities if cap.get("binding_digest")]}

    def command_sources(self):
        descriptor = self.profile.get("descriptor") or {}
        if (descriptor.get("rpc_service") != "rap.v3.RAP"
                and str(descriptor.get("protocol_version")) != "3"):
            return {}
        return {self.motion_addr: self.operation_record()}


@dataclass(frozen=True)
class RunSource(DeviceSource):
    task_id: str

    @classmethod
    def capture(cls, *, task_id, machine_id, motion_addr, media_stream_base, profile):
        if not str(task_id or "").strip() or not str(machine_id or "").strip():
            raise ValueError("run source requires task and machine identity")
        source = DeviceSource.capture(machine_id=machine_id, motion_addr=motion_addr,
                                      media_stream_base=media_stream_base, profile=profile)
        return cls(machine_id=source.machine_id, motion_addr=source.motion_addr,
                   media_stream_base=source.media_stream_base, profile=source.profile,
                   task_id=str(task_id))

    def public_target(self):
        return {"task_id": self.task_id, **super().public_target()}

    @property
    def observation_key(self):
        # Status and other existing consumers read identity/address from the
        # first two positions. Only the generation marker is run-specific.
        return (self.machine_id, self.motion_addr, ("run", self.task_id))


def active_run_source(host, machine_id=None):
    """Read the single published pointer; explicit other-device reads stay local."""
    active = getattr(host, "_active", None)
    source = active.get("_execution_source") if isinstance(active, Mapping) else None
    if isinstance(source, RunSource) and (
            machine_id is None or str(machine_id) == source.machine_id):
        return source
    return None


def vla_pose_frame(source):
    """Consume explicit application calibration, never current arm poses."""
    if source is None:
        return None
    import math
    profile = source.profile_copy()
    descriptor = profile.get("descriptor") or {}
    frame = profile.get("vla_rap_pose_frame")
    if frame is None:
        if str(descriptor.get("motion_contract") or "").startswith("rap://robodojo/move-eef"):
            raise ValueError("world-frame VLA requires explicit calibration in the execution profile")
        return None
    if not isinstance(frame, dict) or not isinstance(frame.get("world_from_vla"), dict):
        raise ValueError("invalid VLA calibration: world_from_vla must be an object")
    for side in ("left", "right"):
        transform = frame["world_from_vla"].get(side)
        if not isinstance(transform, dict):
            raise ValueError("invalid VLA calibration: both policy arm transforms are required")
        for field, count in (("rotation", 4), ("translation", 3)):
            values = transform.get(field)
            if (not isinstance(values, list) or len(values) != count or
                    any(isinstance(v, bool) or not isinstance(v, (int, float))
                        or not math.isfinite(v) for v in values)):
                raise ValueError(f"invalid VLA calibration: {field} requires {count} finite numbers")
        if not any(transform["rotation"]):
            raise ValueError("invalid VLA calibration: rotation quaternion is zero")
    return frame
