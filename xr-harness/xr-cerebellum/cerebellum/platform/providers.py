"""Provider contracts used by the XR control plane.

Adapters for vendor VLA, watcher and System 0 implementations implement these
small protocols.  The coordinator only relies on the lifecycle methods, so a
fake provider can be used in tests without importing grpc or a vendor SDK.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol


@dataclass(frozen=True)
class ProviderDescriptor:
    id: str
    version: str = "unknown"
    vendor: str = ""
    notes: str = ""
    capabilities: tuple[str, ...] = ()
    supports_images: bool = False
    supports_preempt: bool = False
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class HealthResult:
    ok: bool
    status: str = "unknown"
    message: str = ""
    details: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ExecutionRequest:
    run_id: str
    revision: int
    execution_id: str
    instruction: str
    robot_id: str = "default"
    config: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PreemptResult:
    accepted: bool
    pending: bool = False
    message: str = ""


@dataclass(frozen=True)
class WatcherRequest:
    run_id: str
    revision: int
    execution_id: str
    robot_id: str = "default"
    config: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class WatcherPatch:
    values: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AuthorizedCommand:
    robot_id: str
    command: Mapping[str, Any]
    approval_id: str
    reason: str


class VlaProvider(Protocol):
    id: str

    def describe(self) -> ProviderDescriptor: ...
    def health(self) -> Any: ...
    def start(self, request: ExecutionRequest) -> Any: ...
    def preempt(self, handle: Any, reason: str) -> Any: ...


class WatcherProvider(Protocol):
    id: str

    def describe(self) -> ProviderDescriptor: ...
    def start(self, request: WatcherRequest) -> Any: ...
    def update(self, handle: Any, patch: WatcherPatch) -> Any: ...
    def stop(self, handle: Any) -> Any: ...


class System0Adapter(Protocol):
    def status(self, robot_id: str) -> Any: ...
    def observe(self, robot_id: str) -> Any: ...
    def safe_stop(self, robot_id: str, reason: str) -> Any: ...
    def execute(self, command: AuthorizedCommand) -> Any: ...

