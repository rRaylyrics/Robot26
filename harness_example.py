import os

import msgpack
import msgpack_numpy
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect
from websockets.sync.server import serve

from process_observation import process_observation
from process_observation.qwen_vision import ENV_PATH, QwenError, load_dotenv
from process_observation.subtask import SubtaskPlanner
from process_prediction import process_prediction
from terminal_output import observation_for_terminal, send_with_terminal_output


API_URL = os.environ.get("WALLX_ENDPOINT", "wss://maas-api.x2robot.com/v1/vla/wallx")
API_KEY = os.environ.get("WALLX_API_KEY")
if API_KEY is None:
    API_KEY = load_dotenv(ENV_PATH).get("WALLX_API_KEY", "")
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


def send_observation(api_ws, payload):
    send_with_terminal_output(
        api_ws, payload, "Wall-X", pack_payload=pack, display_payload=observation_for_terminal(payload)
    )


def receive_prediction(api_ws):
    reply = unpack(api_ws.recv(timeout=TIMEOUT))
    if not isinstance(reply, dict):
        raise ValueError("API reply must be an object")
    return reply


def return_prediction(client_ws, reply):
    send_with_terminal_output(client_ws, reply, "Client", pack_payload=pack)


def handle_client(client_ws):
    headers = {"Authorization": f"Bearer {API_KEY}"} if API_KEY else None
    planner = SubtaskPlanner()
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
                payload = process_observation(request, planner=planner)
                send_observation(api_ws, payload)
                prediction = receive_prediction(api_ws)
                reply = process_prediction(prediction, payload["embodiment"])
                return_prediction(client_ws, reply)
                print("error returned" if "error" in reply else "chunk returned", flush=True)
    except ConnectionClosed:
        pass
    except QwenError as exc:
        print(f"Subtask planning failed: {exc}", flush=True)
        client_ws.close(code=1011, reason="Subtask planning failed")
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
