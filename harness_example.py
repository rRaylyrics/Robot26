import argparse
from functools import partial
import os
from pathlib import Path
from time import monotonic
from traceback import extract_tb

import msgpack
import msgpack_numpy
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect
from websockets.sync.server import serve

from harness_protocol import ProtocolError
from process_observation import process_observation
from process_observation.decision import DecisionBackend
from process_observation.observations import ARMS
from process_observation.qwen_vision import ENV_PATH, QwenError, load_dotenv
from process_observation.session import ObservationSession, ObservationSessionEnded
from process_prediction import process_prediction
from run_log import record_event, run_logging
from terminal_output import observation_for_terminal, send_with_terminal_output


API_URL = os.environ.get("WALLX_ENDPOINT", "wss://maas-api.x2robot.com/v1/vla/wallx")
API_KEY = os.environ.get("WALLX_API_KEY")
if API_KEY is None:
    API_KEY = load_dotenv(ENV_PATH).get("WALLX_API_KEY", "")
TIMEOUT = 60
MAX_SIZE = 64 * 1024 * 1024
POLL_INTERVAL = 0.05
LOG_DIRECTORY = Path(__file__).resolve().parent / "logs"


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
            session.record("wallx_response_timeout")
            raise TimeoutError("Wall-X response timed out")
        try:
            return api_ws.recv(timeout=min(POLL_INTERVAL, remaining))
        except TimeoutError:
            continue
    return None


def return_prediction(client_ws, reply, *, before_send=None):
    return send_with_terminal_output(client_ws, reply, "Client", pack_payload=pack, before_send=before_send)


def discard_obsolete_response(api_ws, session, deadline):
    if deadline is None:
        return None
    try:
        api_ws.recv(timeout=0)
    except TimeoutError:
        if monotonic() >= deadline:
            session.record("wallx_response_timeout", obsolete=True)
            raise TimeoutError("Obsolete Wall-X response timed out") from None
        return deadline
    session.record("wallx_response_discarded")
    print("Discarded obsolete Wall-X response", flush=True)
    return None


def record_client_reply(session, reply, kind, **fields):
    actions = None
    if kind != "api_error":
        actions = {arm: {key: reply["actions"][arm][key] for key in ("position", "rotation_rpy", "gripper")}
                   for arm in ARMS}
    session.record("client_reply_sent", kind=kind, actions=actions, **fields)


def return_hold(client_ws, session, embodiment, reason):
    session.poll()
    reply = session.hold(embodiment)
    return_prediction(client_ws, reply)
    record_client_reply(session, reply, "hold", reason=reason)
    print("hold chunk returned", flush=True)


def run_sync_loop(client_ws, api_ws, session):
    obsolete_deadline = None
    while True:
        # 1. 接收 Client 观测。
        request = receive_observation(client_ws)

        # 2. 处理观测，取得当前子任务指令。
        payload = process_observation(request)
        motion = session.observe(payload)
        obsolete_deadline = discard_obsolete_response(api_ws, session, obsolete_deadline)
        embodiment = payload["embodiment"]
        if motion is None or obsolete_deadline is not None or not session.allows(motion):
            reason = "draining_wallx_response" if obsolete_deadline is not None else session.phase
            return_hold(client_ws, session, embodiment, reason)
            continue

        # 3. 将观测和当前指令发给 Wall-X。
        send_observation(api_ws, {**payload, "instruction": motion.instruction})
        session.record("wallx_request_sent", instruction=motion.instruction, embodiment=embodiment)

        # 4. 接收 Wall-X 的预测。
        deadline = monotonic() + TIMEOUT
        frame = wait_for_prediction(api_ws, session, motion, deadline)
        if frame is None:
            obsolete_deadline = deadline
            session.record("wallx_request_abandoned", request_generation=motion.generation)
            print("Abandoned pending Wall-X action for handoff", flush=True)
            return_hold(client_ws, session, embodiment, "wallx_request_abandoned")
            continue
        session.record("wallx_response_received", request_generation=motion.generation)
        if not session.allows(motion):
            session.record("wallx_motion_discarded", request_generation=motion.generation)
            print("Discarded obsolete Wall-X action chunk", flush=True)
            return_hold(client_ws, session, embodiment, "wallx_motion_discarded")
            continue

        # 5. 解码并校验预测动作。
        prediction = unpack(frame)
        if not isinstance(prediction, dict):
            raise ProtocolError("API reply must be an object")
        try:
            reply = process_prediction(prediction, embodiment)
        except (KeyError, TypeError, ValueError) as error:
            session.record("wallx_action_invalid", error_type=type(error).__name__)
            raise

        # 6. 发送前复核子任务状态，再把动作发给 Client。
        if not return_prediction(client_ws, reply, before_send=lambda: session.allows(motion)):
            session.record("wallx_motion_discarded", request_generation=motion.generation)
            print("Discarded obsolete Wall-X action chunk", flush=True)
            return_hold(client_ws, session, embodiment, "wallx_motion_discarded")
            continue

        if "error" not in reply:
            session.action_sent(reply)
            record_client_reply(session, reply, "motion", instruction=motion.instruction)
        else:
            record_client_reply(session, reply, "api_error", instruction=motion.instruction)
        print("error returned" if "error" in reply else "chunk returned", flush=True)


def handle_client(client_ws, *, decision_backend: DecisionBackend | None = None, jev_judge=None):
    headers = {"Authorization": f"Bearer {API_KEY}"} if API_KEY else None
    session = ObservationSession(decision_backend=decision_backend, jev_judge=jev_judge)
    session.record("session_started", judge_backend="fast" if decision_backend is not None else session.judge_backend)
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
            session.record("metadata_forwarded")
            print("Wall-X metadata forwarded; waiting for Client observation", flush=True)
            run_sync_loop(client_ws, api_ws, session)
    except ConnectionClosed as closed:
        frames = extract_tb(closed.__traceback__)
        operation = next(
            (frame.name for frame in reversed(frames) if frame.filename == __file__),
            "handle_client",
        )
        received_code = closed.rcvd.code if closed.rcvd else None
        session.record("session_ended", status="connection_closed",
                       operation=operation, received_close_code=received_code,
                       sent_close_code=closed.sent.code if closed.sent else None)
        print(f"WebSocket closed during {operation} (code {received_code})", flush=True)
    except ObservationSessionEnded as end:
        session.record("session_ended", status=end.status)
        print(f"Observation session ended: {end.status}", flush=True)
        client_ws.close(code=1000, reason=f"Observation session ended: {end.status}")
    except QwenError as exc:
        session.record("session_ended", status="qwen_error", reason=str(exc))
        print(f"Observation processing failed: {exc}", flush=True)
        client_ws.close(code=1011, reason="Observation processing failed")
    except Exception as exc:
        frames = extract_tb(exc.__traceback__)
        path = " -> ".join(f"{frame.name}:{frame.lineno}" for frame in frames)
        reason = str(exc) if isinstance(exc, ProtocolError) else None
        session.record("session_ended", status="error", error_type=type(exc).__name__,
                       reason=reason, traceback_path=path)
        detail = f": {reason}" if reason else ""
        print(f"Example failed: {type(exc).__name__}{detail} [{path}]; stop client inference.", flush=True)
        client_ws.close(code=1011, reason="Invalid data or API failure")
    finally:
        session.close()


def serve_harness(*, decision_backend: DecisionBackend | None = None, jev_judge=None):
    if decision_backend is not None and jev_judge is not None:
        raise ValueError("Select either the fast decision backend or local Jev judgment.")
    host = os.environ.get("HARNESS_HOST", "0.0.0.0")
    port = int(os.environ.get("HARNESS_PORT", "8001"))
    handler = partial(handle_client, decision_backend=decision_backend, jev_judge=jev_judge)
    backend = "jev" if jev_judge is not None else "fast" if decision_backend is not None else "qwen"
    with run_logging(LOG_DIRECTORY) as log_path:
        print(f"Harness log: {log_path}", flush=True)
        try:
            with serve(
                handler, host, port, max_size=MAX_SIZE, ping_interval=None, compression=None
            ) as server:
                record_event("harness_started", host=host, port=server.socket.getsockname()[1],
                             judge_backend=backend)
                print(f"Harness listening on {host}:{port} (judge: {backend})", flush=True)
                server.serve_forever()
        except KeyboardInterrupt:
            print("Example exited; confirm client inference is stopped.")
        finally:
            record_event("harness_stopped")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run the Robot26 synchronous Harness.")
    parser.add_argument("--judge-backend", choices=("qwen", "jev"), default="qwen",
                        help="Subtask judgment backend. Planning uses Qwen.")
    parser.add_argument("--jev-weights", type=Path, help="Local weights directory for the Jev backend.")
    args = parser.parse_args(argv)
    if args.judge_backend == "qwen":
        serve_harness()
        return
    if args.jev_weights is None or not args.jev_weights.is_dir():
        parser.error("--judge-backend jev requires --jev-weights pointing to a local model directory")

    from process_observation.jev_judge import JevJudge
    from process_observation.jev_vision import JevVision

    print("Loading local Jev-Vision before accepting Client connections", flush=True)
    serve_harness(jev_judge=JevJudge(JevVision(args.jev_weights)))


if __name__ == "__main__":
    main()
