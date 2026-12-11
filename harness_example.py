import os
from time import monotonic
from traceback import extract_tb

import msgpack
import msgpack_numpy
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect
from websockets.sync.server import serve

from harness_protocol import ProtocolError
from process_observation import process_observation
from process_observation.qwen_vision import ENV_PATH, QwenError, load_dotenv
from process_observation.session import ObservationSession, ObservationSessionEnded
from process_prediction import process_prediction
from terminal_output import observation_for_terminal, send_with_terminal_output


API_URL = os.environ.get("WALLX_ENDPOINT", "wss://maas-api.x2robot.com/v1/vla/wallx")
API_KEY = os.environ.get("WALLX_API_KEY")
if API_KEY is None:
    API_KEY = load_dotenv(ENV_PATH).get("WALLX_API_KEY", "")
TIMEOUT = 60
MAX_SIZE = 64 * 1024 * 1024
POLL_INTERVAL = 0.05


def unpack(frame):
    if not isinstance(frame, bytes):
        raise ProtocolError("expected binary MessagePack frame")
    return msgpack.unpackb(frame, raw=False, object_hook=msgpack_numpy.decode)


def pack(value):
    return msgpack.packb(value, use_bin_type=True, default=msgpack_numpy.encode)


def receive_observation(client_ws):
    request = unpack(client_ws.recv())
    if not isinstance(request, dict):
        raise ProtocolError("request must be an object")
    return request


def send_observation(api_ws, payload):
    send_with_terminal_output(
        api_ws, payload, "Wall-X", pack_payload=pack, display_payload=observation_for_terminal(payload)
    )


def wait_for_prediction(api_ws, session, motion, deadline):
    while session.allows(motion):
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("Wall-X response timed out")
        try:
            return api_ws.recv(timeout=min(POLL_INTERVAL, remaining))
        except TimeoutError:
            continue
    return None


def return_prediction(client_ws, reply, *, before_send=None):
    return send_with_terminal_output(client_ws, reply, "Client", pack_payload=pack, before_send=before_send)


def discard_obsolete_response(api_ws, deadline):
    if deadline is None:
        return None
    try:
        api_ws.recv(timeout=0)
    except TimeoutError:
        if monotonic() >= deadline:
            raise TimeoutError("Obsolete Wall-X response timed out") from None
        return deadline
    print("Discarded obsolete Wall-X response", flush=True)
    return None


def return_hold(client_ws, session, embodiment):
    session.poll()
    return_prediction(client_ws, session.hold(embodiment))
    print("hold chunk returned", flush=True)


def run_sync_loop(client_ws, api_ws, session):
    obsolete_deadline = None
    while True:
        # 1. 接收 Client 观测。
        request = receive_observation(client_ws)

        # 2. 处理观测，取得当前子任务指令。
        payload = process_observation(request)
        motion = session.observe(payload)
        obsolete_deadline = discard_obsolete_response(api_ws, obsolete_deadline)
        embodiment = payload["embodiment"]
        if motion is None or obsolete_deadline is not None or not session.allows(motion):
            return_hold(client_ws, session, embodiment)
            continue

        # 3. 将观测和当前指令发给 Wall-X。
        send_observation(api_ws, {**payload, "instruction": motion.instruction})

        # 4. 接收 Wall-X 的预测。
        deadline = monotonic() + TIMEOUT
        frame = wait_for_prediction(api_ws, session, motion, deadline)
        if frame is None:
            obsolete_deadline = deadline
            print("Abandoned pending Wall-X action for handoff", flush=True)
            return_hold(client_ws, session, embodiment)
            continue
        if not session.allows(motion):
            print("Discarded obsolete Wall-X action chunk", flush=True)
            return_hold(client_ws, session, embodiment)
            continue

        # 5. 解码并校验预测动作。
        prediction = unpack(frame)
        if not isinstance(prediction, dict):
            raise ProtocolError("API reply must be an object")
        reply = process_prediction(prediction, embodiment)

        # 6. 发送前复核子任务状态，再把动作发给 Client。
        if not return_prediction(client_ws, reply, before_send=lambda: session.allows(motion)):
            print("Discarded obsolete Wall-X action chunk", flush=True)
            return_hold(client_ws, session, embodiment)
            continue

        if "error" not in reply:
            session.action_sent(reply)
        print("error returned" if "error" in reply else "chunk returned", flush=True)


def handle_client(client_ws):
    headers = {"Authorization": f"Bearer {API_KEY}"} if API_KEY else None
    session = ObservationSession()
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
                raise ProtocolError("expected Wall-X metadata object without an error")
            client_ws.send(metadata_frame)
            print("Wall-X metadata forwarded; waiting for Client observation", flush=True)
            run_sync_loop(client_ws, api_ws, session)
    except ConnectionClosed as exc:
        frames = extract_tb(exc.__traceback__)
        operation = next(
            (frame.name for frame in reversed(frames) if frame.filename == __file__),
            "handle_client",
        )
        code = exc.rcvd.code if exc.rcvd else "none"
        print(f"WebSocket closed during {operation} (code {code})", flush=True)
    except ObservationSessionEnded as end:
        print(f"Observation session ended: {end.status}", flush=True)
        client_ws.close(code=1000, reason=f"Observation session ended: {end.status}")
    except QwenError as exc:
        print(f"Observation processing failed: {exc}", flush=True)
        client_ws.close(code=1011, reason="Observation processing failed")
    except Exception as exc:
        frames = extract_tb(exc.__traceback__)
        path = " -> ".join(f"{frame.name}:{frame.lineno}" for frame in frames)
        detail = f": {exc}" if isinstance(exc, ProtocolError) else ""
        print(f"Example failed: {type(exc).__name__}{detail} [{path}]; stop client inference.", flush=True)
        client_ws.close(code=1011, reason="Invalid data or API failure")
    finally:
        session.close()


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
