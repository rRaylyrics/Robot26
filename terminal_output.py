import base64
import json
import sys

import numpy as np


def terminal_json_value(value):
    if isinstance(value, bytes):
        return {"encoding": "base64", "data": base64.b64encode(value).decode("ascii")}
    if isinstance(value, np.ndarray):
        return {"dtype": str(value.dtype), "shape": list(value.shape), "data": value.tolist()}
    if isinstance(value, np.generic):
        return value.item()
    raise TypeError(f"Cannot represent {type(value).__name__} as JSON")


def observation_for_terminal(payload):
    observation = payload.get("observation")
    if not isinstance(observation, dict):
        return payload
    images = observation.get("images")
    if not isinstance(images, dict):
        return payload
    camera_keys = ("front", "left_wrist", "right_wrist", b"front", b"left_wrist", b"right_wrist")
    remaining_images = {key: value for key, value in images.items() if key not in camera_keys}
    return {**payload, "observation": {**observation, "images": remaining_images}}


def send_with_terminal_output(websocket, payload, destination, *, pack_payload, display_payload=None, before_send=None):
    frame = pack_payload(payload)
    shown = payload if display_payload is None else display_payload
    try:
        record = json.dumps({"destination": destination, "payload": shown},
                            default=terminal_json_value, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        display_frame = frame if shown is payload else pack_payload(shown)
        record = json.dumps({"destination": destination, "encoding": "messagepack/base64",
                             "payload": base64.b64encode(display_frame).decode("ascii")})
    sys.stdout.write(record + "\n")
    sys.stdout.flush()
    if before_send is not None and not before_send():
        return False
    websocket.send(frame)
    return True
