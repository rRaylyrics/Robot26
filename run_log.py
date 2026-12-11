"""Write structured diagnostics for a local Harness run."""

from contextlib import contextmanager
from datetime import datetime
import json
import logging
from pathlib import Path

from process_observation.observations import state_value
from process_observation.qwen_vision import LabeledImage


LOGGER = logging.getLogger("robot26.run")
LOGGER.setLevel(logging.INFO)
LOGGER.propagate = False


@contextmanager
def run_logging(directory):
    directory.mkdir(parents=True, exist_ok=True)
    name = datetime.now().strftime("harness-%Y%m%d-%H%M%S-%f.jsonl")
    path = directory / name
    handler = logging.FileHandler(path, mode="x", encoding="utf-8", errors="backslashreplace")
    LOGGER.addHandler(handler)
    try:
        yield path
    finally:
        LOGGER.removeHandler(handler)
        handler.close()


def save_judgment_frames(session_id, status, before, after, *, input_frames=()):
    handler = next((item for item in LOGGER.handlers if isinstance(item, logging.FileHandler)), None)
    if handler is None:
        return {}

    log_path = Path(handler.baseFilename)
    relative_dir = Path(f"{log_path.stem}-frames", session_id, f"{after.number}-{status}")
    directory = log_path.parent / relative_dir
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        record_event("judgment_frame_save_error", session_id=session_id, after_observation=after.number,
                     error_type=type(error).__name__)
        return {}

    frames = input_frames or (
        LabeledImage(f"{phase}.{camera}", mime_type, data)
        for phase, observation in (("before", before), ("after", after))
        for camera, (mime_type, data) in observation.images.items()
    )
    paths = {}
    for frame in frames:
        extension = "png" if frame.mime_type == "image/png" else "jpg"
        filename = f"{frame.label}.{extension}"
        try:
            (directory / filename).write_bytes(frame.data)
        except OSError as error:
            record_event("judgment_frame_save_error", session_id=session_id, after_observation=after.number,
                         source=frame.label, error_type=type(error).__name__)
        else:
            paths[frame.label] = (relative_dir / filename).as_posix()
    return paths


def record_event(event, **fields):
    if not LOGGER.handlers:
        return
    timestamp = datetime.now().astimezone().isoformat(timespec="milliseconds")
    record = {"timestamp": timestamp, "event": event, **fields}
    try:
        line = json.dumps(record, default=state_value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        line = json.dumps({"timestamp": timestamp, "event": "log_encoding_error",
                           "source_event": event, "session_id": fields.get("session_id")})
    LOGGER.info("%s", line)
