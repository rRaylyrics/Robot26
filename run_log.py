"""Write structured diagnostics for a local Harness run."""

from contextlib import contextmanager
from datetime import datetime
import json
import logging

from process_observation.observations import state_value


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
