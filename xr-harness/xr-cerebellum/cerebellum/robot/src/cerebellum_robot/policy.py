"""Declarative MCP policy registry and shared Replay/Plan workflow helpers."""

from __future__ import annotations

import itertools
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

import yaml


CAMERAS = ("camera_front", "camera_left", "camera_right")
MODEL_FPS = 20.0
PREFERRED_INTERVAL_FRAMES = 8
SUPPORTED_IMPLEMENTATIONS = frozenset(
    {"plan_latest_replay", "backfill_plan_query_images"}
)


@dataclass(frozen=True)
class PolicyDefinition:
    name: str
    description: str
    implementation: str
    parameters: Mapping[str, Any]
    safety: Mapping[str, Any]
    source_script: str
    source: Path

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "implementation": self.implementation,
            "parameters": dict(self.parameters),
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
        safety = document.get("safety") or {}
        if not isinstance(parameters, Mapping) or not isinstance(safety, Mapping):
            raise ValueError(f"policy parameters/safety must be mappings: {path}")
        if safety.get("robot_motion") is not False:
            raise ValueError(f"registered policy must declare robot_motion: false: {path}")
        return PolicyDefinition(
            name=name,
            description=str(document.get("description") or "").strip(),
            implementation=implementation,
            parameters=dict(parameters),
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


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def select_replay_sample_indices(
    timestamps_by_sample: dict[int, int],
) -> tuple[int, int, int]:
    """Choose the latest triplet closest to Wall-X's preferred 8-frame spacing."""
    ordered = sorted(timestamps_by_sample)
    if len(ordered) < 3:
        raise RuntimeError(
            f"Replay clip returned {len(ordered)} samples; three are required"
        )
    interval_ms = PREFERRED_INTERVAL_FRAMES * 1000.0 / MODEL_FPS
    latest_ms = timestamps_by_sample[ordered[-1]]
    targets = (latest_ms - 2 * interval_ms, latest_ms - interval_ms, latest_ms)

    def score(candidate: Iterable[int]) -> tuple[float, int]:
        values = tuple(candidate)
        error = sum(
            abs(timestamps_by_sample[index] - target)
            for index, target in zip(values, targets, strict=True)
        )
        return error, -sum(timestamps_by_sample[index] for index in values)

    return min(itertools.combinations(ordered, 3), key=score)


def extract_replay_observations(clip: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Extract three synchronized Plan observations from a saved Replay clip."""
    output_dir = Path(str(clip["output_dir"])).resolve()
    frames_path = Path(str(clip["frames_path"])).resolve()
    frames_path.relative_to(output_dir)
    records = _read_jsonl(frames_path)

    by_sample: dict[int, dict[str, dict[str, Any]]] = {}
    timestamps: dict[int, int] = {}
    for record in records:
        sample_index = int(record["sample_index"])
        camera = str(record["camera"])
        if camera not in CAMERAS:
            continue
        by_sample.setdefault(sample_index, {})[camera] = record
        timestamp_ms = int(record["timestamp_unix_ms"])
        if sample_index in timestamps and timestamps[sample_index] != timestamp_ms:
            raise RuntimeError(f"sample {sample_index} has inconsistent timestamps")
        timestamps[sample_index] = timestamp_ms

    complete_timestamps = {
        index: timestamp
        for index, timestamp in timestamps.items()
        if set(by_sample.get(index, {})) == set(CAMERAS)
    }
    selected = select_replay_sample_indices(complete_timestamps)
    first_timestamp_ms = complete_timestamps[selected[0]]
    stream_bytes: dict[str, bytes] = {}
    videos = clip["videos"]
    if not isinstance(videos, Mapping):
        raise RuntimeError("Replay clip videos must be a mapping")
    for camera in CAMERAS:
        video = videos[camera]
        if not isinstance(video, Mapping):
            raise RuntimeError(f"Replay clip video metadata is invalid: {camera}")
        stream_path = Path(str(video["mjpeg_path"])).resolve()
        stream_path.relative_to(output_dir)
        stream_bytes[camera] = stream_path.read_bytes()

    observations: list[dict[str, Any]] = []
    view_keys = {
        "camera_front": "face_image",
        "camera_left": "left_image",
        "camera_right": "right_image",
    }
    for ordinal, sample_index in enumerate(selected):
        observation: dict[str, Any] = {
            "frame_index": round(
                (complete_timestamps[sample_index] - first_timestamp_ms)
                * MODEL_FPS
                / 1000.0
            )
        }
        for camera in CAMERAS:
            record = by_sample[sample_index][camera]
            image_format = str(record["format"]).lower()
            if image_format not in {"jpg", "jpeg"}:
                raise RuntimeError(
                    f"unsupported Replay image format for {camera}: {image_format}"
                )
            start = int(record["byte_offset"])
            expected = int(record["encoded_size"])
            payload = stream_bytes[camera][start : start + expected]
            if len(payload) != expected:
                raise RuntimeError(f"truncated MJPEG payload for {camera}")
            image_path = output_dir / f"plan-{ordinal}-{camera}.jpg"
            image_path.write_bytes(payload)
            observation[view_keys[camera]] = str(image_path)
        observations.append(observation)

    frame_indices = [int(item["frame_index"]) for item in observations]
    if any(
        newer <= older
        for older, newer in zip(frame_indices, frame_indices[1:])
    ):
        raise RuntimeError(
            "Replay samples collapse on the 20 FPS model timeline; try again"
        )
    return observations


__all__ = [
    "CAMERAS",
    "MODEL_FPS",
    "PREFERRED_INTERVAL_FRAMES",
    "PolicyDefinition",
    "PolicyRegistry",
    "extract_replay_observations",
    "select_replay_sample_indices",
]
