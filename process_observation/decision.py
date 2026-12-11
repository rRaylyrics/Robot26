"""Model-independent input and validation for the fast visual decision stage."""

from collections.abc import Mapping
from dataclasses import dataclass
from io import BytesIO
from math import isclose
from numbers import Real
import re
from time import perf_counter
from typing import Protocol

import numpy as np
from PIL import Image

from .observations import ARMS, encode_context
from .qwen_vision import LabeledImage


STATUS_OPTIONS = (
    ("complete", "The latest view shows that the entire success condition is met."),
    ("running", "The latest view shows continuing progress toward the success condition."),
    ("failed", "The latest view shows clear physical evidence that the action failed."),
    ("uncertain", "The available evidence is insufficient to determine the outcome."),
)
DECISION_QUESTION = (
    "What is the current status of the robot subtask? Use the given success condition "
    "and the labelled camera frames. A closed gripper alone does not prove a grasp."
)
MIN_CONFIDENCE = 0.8
IMAGE_LONG_EDGE = 640
WRIST_TASK = re.compile(r"\b(?:grasp\w*|grip\w*|pinch\w*|knot\w*|thread\w*|drawstrings?|tie|tying|laces?)\b", re.I)


@dataclass(frozen=True)
class DecisionRequest:
    context: str
    question: str
    options: tuple[tuple[str, str], ...]
    images: tuple[LabeledImage, ...]


class DecisionBackend(Protocol):
    def __call__(self, request: DecisionRequest, /) -> Mapping[str, float]:
        """Return probabilities keyed by the four semantic option IDs."""


@dataclass(frozen=True)
class FastJudgment:
    status: str
    probabilities: dict[str, float] | None
    image_sources: tuple[str, ...]
    elapsed_seconds: float
    error: str | None = None


def decision_frames(observation, role, cameras):
    for camera in cameras:
        if camera not in observation.images:
            continue
        mime_type, data = observation.images[camera]
        try:
            with Image.open(BytesIO(data)) as image:
                image.load()
                if max(image.size) > IMAGE_LONG_EDGE or mime_type != "image/jpeg":
                    image.thumbnail((IMAGE_LONG_EDGE, IMAGE_LONG_EDGE), Image.Resampling.LANCZOS)
                    output = BytesIO()
                    image.convert("RGB").save(output, format="JPEG", quality=85)
                    data = output.getvalue()
        except (OSError, ValueError, Image.DecompressionBombError):
            continue
        yield LabeledImage(f"{role}.{camera}", "image/jpeg", data)


def decision_observation(observation, role):
    measured_state = None
    if observation.has_measured_arms():
        measured_state = {
            arm: {key: np.asarray(observation.state[arm][key], dtype=float).tolist()
                  for key in ("position", "rotation_rpy", "gripper")}
            for arm in ARMS
        }
    return {"role": role, "observation_number": observation.number, "measured_state": measured_state}


def score_decision(backend, subtask, observations, frames, started):
    request = DecisionRequest(
        encode_context({"instruction": subtask.instruction, "success_condition": subtask.success_condition,
                        "observations": observations}),
        DECISION_QUESTION, STATUS_OPTIONS, frames,
    )
    sources = tuple(frame.label for frame in frames)
    try:
        scores = backend(request)
    except Exception as error:
        # Adapter diagnostics can include private endpoints or response bodies.
        return FastJudgment("uncertain", None, sources, perf_counter() - started, type(error).__name__)

    option_ids = {status for status, _ in STATUS_OPTIONS}
    if (not isinstance(scores, Mapping) or scores.keys() != option_ids
            or any(isinstance(score, bool) or not isinstance(score, Real) or not 0 <= score <= 1
                   for score in scores.values())
            or not isclose(sum(scores.values()), 1.0, abs_tol=0.001)):
        return FastJudgment("uncertain", None, sources, perf_counter() - started, "invalid_probabilities")
    probabilities = {status: float(scores[status]) for status, _ in STATUS_OPTIONS}
    status = max(probabilities, key=probabilities.__getitem__)
    if probabilities[status] < MIN_CONFIDENCE:
        status = "uncertain"
    return FastJudgment(status, probabilities, sources, perf_counter() - started)


def fast_judge_subtask(backend: DecisionBackend, subtask, start, latest):
    started = perf_counter()
    cameras = ("front", "left_wrist", "right_wrist")
    if WRIST_TASK.search(subtask.instruction):
        cameras = ("left_wrist", "right_wrist", "front")
    after = decision_frames(latest, "after", cameras)
    primary = next(after, None)
    if primary is None:
        return FastJudgment("uncertain", None, (), perf_counter() - started, "no_latest_image")

    latest_state = decision_observation(latest, "after")
    result = score_decision(backend, subtask, (latest_state,), (primary,), started)
    if result.status != "uncertain" or result.error is not None:
        return result

    secondary = next(after, None)
    latest_frames = (primary,) if secondary is None else (primary, secondary)
    selected_cameras = tuple(frame.label.split(".", 1)[1] for frame in latest_frames)
    before_frames = tuple(decision_frames(start, "before", selected_cameras))
    frames = before_frames + latest_frames
    if len(frames) == 1:
        return result
    observations = (decision_observation(start, "before"), latest_state) if before_frames else (latest_state,)
    return score_decision(backend, subtask, observations, frames, started)
