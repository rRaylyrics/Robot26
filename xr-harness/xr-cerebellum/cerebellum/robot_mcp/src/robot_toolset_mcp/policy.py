"""Declarative MCP policy registry and shared workflow helpers."""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

import yaml


CAMERAS = ("camera_front", "camera_left", "camera_right")
MODEL_FPS = 20.0
PREFERRED_INTERVAL_FRAMES = 8
SUPPORTED_IMPLEMENTATIONS = frozenset(
    {
        "backfill_plan_query_images",
        "head_rgbd_target_cloud",
        "object_name_to_grasp_pose",
    }
)


@dataclass(frozen=True)
class PolicyDefinition:
    name: str
    description: str
    implementation: str
    parameters: Mapping[str, Any]
    settings: Mapping[str, Any]
    safety: Mapping[str, Any]
    source_script: str
    source: Path

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "implementation": self.implementation,
            "parameters": dict(self.parameters),
            "settings": dict(self.settings),
            "safety": dict(self.safety),
            "source_script": self.source_script,
            "source": str(self.source),
        }

    def resolve_arguments(self, supplied: Mapping[str, Any]) -> dict[str, Any]:
        unknown = sorted(set(supplied) - set(self.parameters))
        if unknown:
            raise ValueError(
                f"unknown arguments for policy {self.name}: {unknown}"
            )
        result: dict[str, Any] = {}
        for name, raw_specification in self.parameters.items():
            specification = (
                raw_specification
                if isinstance(raw_specification, Mapping)
                else {}
            )
            if name in supplied:
                value = supplied[name]
            elif "default" in specification:
                value = specification["default"]
            elif bool(specification.get("required", False)):
                raise ValueError(
                    f"missing required argument for policy {self.name}: {name}"
                )
            else:
                continue
            expected_type = specification.get("type")
            valid_type = (
                expected_type == "string" and isinstance(value, str)
                or expected_type == "integer"
                and isinstance(value, int)
                and not isinstance(value, bool)
                or expected_type == "boolean"
                and isinstance(value, bool)
                or expected_type is None
            )
            if not valid_type:
                raise ValueError(
                    f"policy {self.name} argument {name} must be {expected_type}"
                )
            allowed = specification.get("enum")
            if isinstance(allowed, list) and value not in allowed:
                raise ValueError(
                    f"policy {self.name} argument {name} must be one of {allowed}"
                )
            minimum = specification.get("minimum")
            maximum = specification.get("maximum")
            if minimum is not None and value < minimum:
                raise ValueError(
                    f"policy {self.name} argument {name} must be >= {minimum}"
                )
            if maximum is not None and value > maximum:
                raise ValueError(
                    f"policy {self.name} argument {name} must be <= {maximum}"
                )
            result[name] = value
        return result


class PolicyRegistry:
    """Load allowlisted declarative policies; never execute file contents."""

    def __init__(self, directory: str | Path | None):
        self.directory = (
            Path(directory).expanduser().resolve()
            if directory is not None
            else None
        )
        self._policies: dict[str, PolicyDefinition] = {}
        if self.directory is not None and self.directory.is_dir():
            for path in sorted(
                (*self.directory.glob("*.yaml"), *self.directory.glob("*.yml"))
            ):
                definition = self._load(path)
                if definition.name in self._policies:
                    raise ValueError(f"duplicate policy name: {definition.name}")
                self._policies[definition.name] = definition

    @staticmethod
    def _load(path: Path) -> PolicyDefinition:
        document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not isinstance(document, Mapping):
            raise ValueError(f"policy root must be a mapping: {path}")
        if int(document.get("version", 0)) != 1:
            raise ValueError(f"unsupported policy version in {path}")
        name = str(document.get("name") or "").strip()
        if (
            not name
            or len(name) > 128
            or any(
                not (character.isalnum() or character in "-._")
                for character in name
            )
        ):
            raise ValueError(f"invalid policy name in {path}: {name!r}")
        implementation = str(document.get("implementation") or "").strip()
        if implementation not in SUPPORTED_IMPLEMENTATIONS:
            raise ValueError(
                f"unsupported policy implementation in {path}: {implementation!r}"
            )
        parameters = document.get("parameters") or {}
        settings = document.get("settings") or {}
        safety = document.get("safety") or {}
        if not all(
            isinstance(value, Mapping) for value in (parameters, settings, safety)
        ):
            raise ValueError(
                f"policy parameters/settings/safety must be mappings: {path}"
            )
        if safety.get("robot_motion") is not False:
            raise ValueError(f"registered policy must declare robot_motion: false: {path}")
        return PolicyDefinition(
            name=name,
            description=str(document.get("description") or "").strip(),
            implementation=implementation,
            parameters=dict(parameters),
            settings=dict(settings),
            safety=dict(safety),
            source_script=str(document.get("source_script") or ""),
            source=path.resolve(),
        )

    def list(self) -> list[dict[str, Any]]:
        return [self._policies[name].to_dict() for name in sorted(self._policies)]

    def get(self, name: str) -> PolicyDefinition:
        try:
            return self._policies[name]
        except KeyError as exc:
            raise ValueError(f"unknown policy: {name}") from exc


def select_best_grasp(grasps: Iterable[Mapping[str, Any]]) -> dict[str, Any] | None:
    """Return the highest-scoring grasp while preserving input order for ties."""
    candidates = [dict(grasp) for grasp in grasps]
    if not candidates:
        return None

    def score(item: tuple[int, Mapping[str, Any]]) -> tuple[float, int]:
        index, grasp = item
        try:
            value = float(grasp.get("score", float("-inf")))
        except (TypeError, ValueError):
            value = float("-inf")
        if not math.isfinite(value):
            value = float("-inf")
        return value, -index

    _, selected = max(enumerate(candidates), key=score)
    return dict(selected)


__all__ = [
    "CAMERAS",
    "MODEL_FPS",
    "PREFERRED_INTERVAL_FRAMES",
    "PolicyDefinition",
    "PolicyRegistry",
    "select_best_grasp",
]
