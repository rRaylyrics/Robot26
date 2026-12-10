import copy
import os

import msgpack
import msgpack_numpy
import numpy as np
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect
from websockets.sync.server import serve


API_URL = os.environ.get("WALLX_ENDPOINT", "wss://maas-api.x2robot.com/v1/vla/wallx")
API_KEY = os.environ.get("WALLX_API_KEY", "")
TIMEOUT = 60
MAX_SIZE = 64 * 1024 * 1024


def unpack(frame):
    if not isinstance(frame, bytes):
        raise ValueError("expected binary MessagePack frame")
    return msgpack.unpackb(frame, raw=False, object_hook=msgpack_numpy.decode)


def pack(value):
    return msgpack.packb(value, use_bin_type=True, default=msgpack_numpy.encode)


def receive_observation(client_ws):
    request = unpack(client_ws.recv())
    if not isinstance(request, dict):
        raise ValueError("request must be an object")
    return request


def process_observation(request):
    payload = copy.deepcopy(request)
    if any(key in payload for key in ("use_rtc", "prev_action_chunk", "inference_delay")):
        raise ValueError("this example uses sync inference without RTC")
    if payload.get("normalization") != "provided":
        raise ValueError("normalization must be provided")
    instruction = payload.get("instruction")
    if not isinstance(instruction, str) or not instruction.strip():
        raise ValueError("instruction must be a non-empty string")
    payload["instruction"] = instruction.strip()
    return payload


def send_observation(api_ws, payload):
    api_ws.send(pack(payload))


def receive_prediction(api_ws):
    reply = unpack(api_ws.recv(timeout=TIMEOUT))
    if not isinstance(reply, dict):
        raise ValueError("API reply must be an object")
    return reply


def process_prediction(reply, expected_embodiment):
    if "error" in reply:
        return reply
    if reply.get("embodiment") != expected_embodiment:
        raise ValueError("embodiment mismatch")
    gripper_max = {
        "quanta_x1_pro": 1.526,
        "quanta_x1_pro/gripper-g": 1.526,
        "quanta_x1_pro/gripper-h": 4.6,
        "teletwin_desktop/gripper-g": 1.526,
        "teletwin_desktop/gripper-h": 4.6,
    }[expected_embodiment]
    for arm in ("left_ee", "right_ee"):
        block = reply["actions"][arm]
        for key, shape in (("position", (32, 3)), ("rotation_rpy", (32, 3)), ("gripper", (32,))):
            value = np.asarray(block[key], dtype=float)
            if value.shape != shape or not np.isfinite(value).all():
                raise ValueError(f"invalid actions: {arm}.{key}")
            if key == "gripper" and ((value < 0).any() or (value > gripper_max).any()):
                raise ValueError(f"gripper out of range: {arm}.{key}")
    return reply


def return_prediction(client_ws, reply):
    client_ws.send(pack(reply))


def handle_client(client_ws):
    headers = {"Authorization": f"Bearer {API_KEY}"} if API_KEY else None
    try:
        with connect(
            API_URL,
            additional_headers=headers,
            proxy=None,
            open_timeout=30,
            close_timeout=2,
            max_size=MAX_SIZE,
            ping_interval=None,
            compression=None,
        ) as api_ws:
            metadata_frame = api_ws.recv(timeout=TIMEOUT)
            metadata = unpack(metadata_frame)
            if not isinstance(metadata, dict) or "error" in metadata:
                raise ValueError("invalid API handshake")
            client_ws.send(metadata_frame)

            while True:
                request = receive_observation(client_ws)
                payload = process_observation(request)
                send_observation(api_ws, payload)
                prediction = receive_prediction(api_ws)
                reply = process_prediction(prediction, payload["embodiment"])
                return_prediction(client_ws, reply)
                print("error returned" if "error" in reply else "chunk returned", flush=True)
    except ConnectionClosed:
        pass
    except Exception as exc:
        print(f"Example failed: {type(exc).__name__}; stop client inference.", flush=True)
        client_ws.close(code=1011, reason="Invalid data or API failure")


if __name__ == "__main__":
    host = os.environ.get("HARNESS_HOST", "0.0.0.0")
    port = int(os.environ.get("HARNESS_PORT", "8001"))
    try:
        with serve(
            handle_client, host, port, max_size=MAX_SIZE, ping_interval=None, compression=None
        ) as server:
            print(f"Harness listening on {host}:{port}", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        print("Example exited; confirm client inference is stopped.")
