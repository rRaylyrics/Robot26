"""Internal service connections owned by the MCP process."""

from __future__ import annotations

import os
from dataclasses import dataclass
from types import ModuleType
from typing import Any, Iterable

from . import collision_rpc, grasp_rpc, object_pose_rpc, sam3_rpc


@dataclass(frozen=True)
class ServiceConfig:
    """Addresses and shared client settings for one toolset deployment."""

    sam3_address: str
    pose_address: str
    grasp_address: str
    robot_address: str
    timeout_s: float = 5.0
    collision_address: str = "localhost:50055"

    @classmethod
    def from_env(
        cls,
        *,
        host: str | None = None,
        sam3_address: str | None = None,
        pose_address: str | None = None,
        grasp_address: str | None = None,
        robot_address: str | None = None,
        collision_address: str | None = None,
        timeout_s: float = 5.0,
    ) -> "ServiceConfig":
        resolved_host = host or os.environ.get("ROBOT_TOOLSET_HOST", "localhost")
        return cls(
            sam3_address=(
                sam3_address
                or os.environ.get("SAM3_GRPC_ADDR")
                or f"{resolved_host}:50051"
            ),
            pose_address=(
                pose_address
                or os.environ.get("OBJECT_POSE_GRPC_ADDR")
                or f"{resolved_host}:50052"
            ),
            grasp_address=(
                grasp_address
                or os.environ.get("GRASP_GRPC_ADDR")
                or f"{resolved_host}:50053"
            ),
            robot_address=(
                robot_address
                or os.environ.get("ROBOCONTROL_RPC_ADDR")
                or f"{resolved_host}:50054"
            ),
            collision_address=(
                collision_address
                or os.environ.get("COLLISION_GRPC_ADDR")
                or f"{resolved_host}:50055"
            ),
            timeout_s=float(timeout_s),
        )


class _ModuleService:
    """Expose only the public RPC functions of a legacy module client."""

    def __init__(
        self,
        module: ModuleType,
        address: str,
        methods: Iterable[str],
    ):
        self.address = address
        self._module = module
        self._methods = frozenset(methods)
        module.set_address(address)

    def __getattr__(self, name: str):
        if name not in self._methods:
            raise AttributeError(
                f"{type(self).__name__} has no RPC method {name!r}"
            )
        return getattr(self._module, name)

    def close(self) -> None:
        close = getattr(self._module, "close", None)
        if close is not None:
            close()


class McpServiceConnections:
    """Connections used internally by one MCP process."""

    _SERVICE_ALIASES = {
        "sam3": "sam3",
        "sam": "sam3",
        "pose": "pose",
        "object_pose": "pose",
        "objectpose": "pose",
        "grasp": "grasp",
        "robot": "robot",
        "robocontrol": "robot",
        "collision": "collision",
        "moveit": "collision",
    }

    def __init__(
        self,
        host: str | None = None,
        *,
        sam3_address: str | None = None,
        pose_address: str | None = None,
        grasp_address: str | None = None,
        robot_address: str | None = None,
        collision_address: str | None = None,
        timeout_s: float = 5.0,
        observation_timeout_s: float = 15.0,
        motion_timeout_s: float = 120.0,
        record_timeout_s: float = 930.0,
        robot_client=None,
    ):
        self.config = ServiceConfig.from_env(
            host=host,
            sam3_address=sam3_address,
            pose_address=pose_address,
            grasp_address=grasp_address,
            robot_address=robot_address,
            collision_address=collision_address,
            timeout_s=timeout_s,
        )
        self.sam3 = _ModuleService(
            sam3_rpc,
            self.config.sam3_address,
            (
                "detect_object",
                "segment_object",
                "detect_object_all",
                "health",
            ),
        )
        self.pose = _ModuleService(
            object_pose_rpc,
            self.config.pose_address,
            (
                "estimate_object_pose",
                "locate_object",
                "locate_obj",
                "health",
            ),
        )
        self.object_pose = self.pose
        self.grasp = _ModuleService(
            grasp_rpc,
            self.config.grasp_address,
            ("estimate_grasp_poses", "health"),
        )
        if robot_client is not None:
            self.robot = robot_client
        else:
            # RAP clients must not load the unrelated legacy motion.proto into
            # the host platform's descriptor pool.
            from .robot_rpc import RobotRpc
            self.robot = RobotRpc(
                self.config.robot_address,
                timeout_s=self.config.timeout_s,
                observation_timeout_s=observation_timeout_s,
                motion_timeout_s=motion_timeout_s,
                record_timeout_s=record_timeout_s,
            )
        self.robocontrol = self.robot
        self.collision = _ModuleService(
            collision_rpc,
            self.config.collision_address,
            ("check_state", "check_trajectory", "get_model_info", "health"),
        )
        self._closed = False

    def _resolve_service(self, name: str):
        normalized = name.strip().lower().replace("-", "_")
        attribute = self._SERVICE_ALIASES.get(normalized)
        if attribute is None:
            available = ", ".join(sorted(self._SERVICE_ALIASES))
            raise ValueError(
                f"unknown service {name!r}; available services: {available}"
            )
        return attribute, getattr(self, attribute)

    def request(self, operation: str, *args: Any, **kwargs: Any) -> Any:
        """Call an RPC using ``service.method`` notation.

        Example: ``request("sam3.segment_object", image, prompt="banana")``.
        """
        if self._closed:
            raise RuntimeError("MCP service connections are closed")
        try:
            service_name, method_name = operation.split(".", 1)
        except ValueError as exc:
            raise ValueError(
                "operation must use 'service.method' notation"
            ) from exc
        if not method_name or method_name.startswith("_"):
            raise ValueError(f"invalid RPC method: {method_name!r}")
        _, service = self._resolve_service(service_name)
        method = getattr(service, method_name, None)
        if method is None or not callable(method):
            raise ValueError(f"unknown operation {operation!r}")
        return method(*args, **kwargs)

    def health(
        self,
        services: Iterable[str] = (
            "sam3",
            "pose",
            "grasp",
            "robot",
            "collision",
        ),
    ) -> dict[str, dict]:
        """Return per-service health without failing the whole check."""
        if self._closed:
            raise RuntimeError("MCP service connections are closed")
        results: dict[str, dict] = {}
        seen: set[str] = set()
        for requested_name in services:
            canonical_name, service = self._resolve_service(requested_name)
            if canonical_name in seen:
                continue
            seen.add(canonical_name)
            try:
                if canonical_name == "robot":
                    detail = service.health()
                else:
                    detail = service.health(timeout_s=self.config.timeout_s)
                results[canonical_name] = {"reachable": True, **detail}
            except Exception as exc:
                results[canonical_name] = {
                    "reachable": False,
                    "healthy": False,
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                }
        return results

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.robot.close()
        self.sam3.close()
        self.pose.close()
        self.grasp.close()
        self.collision.close()

    def __enter__(self) -> "McpServiceConnections":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


__all__ = ["McpServiceConnections", "ServiceConfig"]
