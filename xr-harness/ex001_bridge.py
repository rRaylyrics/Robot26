"""Bounded XR Brain access to the official EX001 Client and read-only SDK."""

import argparse
import base64
import hmac
import json
import logging
import os
import re
import signal
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from ex001.sdk import SDK, arms_stationary
from ex001.client import Client, SUPPORTED_EMBODIMENTS


BATCH_LIMIT_S = 480
STEP_LIMIT_S = 30
OBSERVATION_LIMIT_S = 8
MONITOR_CAPTURE_LIMIT_S = 3
OBSERVATION_ADMISSION_S = 30
MAX_OBSERVATIONS = 32
MAX_JPEG_BYTES = 2 * 1024 * 1024
RUN_ID = r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}"
RUN_PATH = re.compile(rf"/v1/runs/({RUN_ID})(/stop)?")
LOG = logging.getLogger(__name__)


class BridgeError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code


@dataclass
class Run:
    instruction: str
    fingerprint: tuple | None
    deadline: float = 0
    client: Client | None = None
    state: str = "running"
    stop_confirmed: bool | None = None
    reason: str | None = None


class Bridge:
    """Own a single Client session and enforce fresh evidence for each launch."""
    def __init__(self, observer, client_factory, data_root, *, clock=time.monotonic, remaining_seconds=None):
        self.observer = observer
        self.client_factory = client_factory
        self.capture_root = Path(data_root) / "observations"
        self.capture_root.mkdir(mode=0o700, parents=True)
        self.clock = clock
        self.control = threading.Lock()
        self.capture = threading.Lock()
        self.closed = False
        self.batch_deadline = None if remaining_seconds is None else clock() + remaining_seconds
        self.active_id = None
        self.latest_id = None
        self.generation = 0
        self.runs = {}
        self.admissions = {}

    def _batch_remaining(self):
        return (None if self.batch_deadline is None
                else max(0, self.batch_deadline - self.clock()))

    def _describe(self, run_id):
        run = self.runs[run_id]
        return {
            "ok": True,
            "run_id": run_id,
            "state": run.state,
            "instruction": run.instruction,
            "client_parameters": getattr(run.client, "launch_parameters", None),
            "stop_confirmed": run.stop_confirmed,
            "step_remaining_s": (max(0, run.deadline - self.clock())
                                 if run.state == "running" else 0),
            "batch_remaining_s": self._batch_remaining(),
            "reason": run.reason,
        }

    def _end(self, run, state, reason=None):
        run.state, run.reason = state, reason
        run.stop_confirmed = run.client.process_stopped
        if run.stop_confirmed:
            self.active_id = None
        self.generation += 1

    def _refresh(self):
        if self.active_id is None:
            return
        run = self.runs[self.active_id]
        if run.state != "running":
            return
        try:
            if not run.client.is_running():
                self._end(run, "error", "The official Client is no longer running")
        except TimeoutError as exc:
            self._end(run, "timed_out", str(exc))
        except (RuntimeError, OSError) as exc:
            self._end(run, "error", str(exc))

    def status(self, run_id=None):
        with self.control:
            self._refresh()
            if run_id is not None:
                if run_id not in self.runs:
                    raise BridgeError(404, "run_not_found", "No such EX001 run")
                return self._describe(run_id)
            return {
                "ok": True,
                "motion_enabled": self.client_factory is not None and not self.closed,
                "batch_remaining_s": self._batch_remaining(),
                "active": self._describe(self.active_id) if self.active_id else None,
                "latest": self._describe(self.latest_id) if self.latest_id else None,
            }

    def start(self, body):
        fields = {"request_id", "instruction", "observation_id", "timeout_s"}
        if set(body) - {"rtc"} != fields or type(body.get("rtc", False)) is not bool:
            raise BridgeError(400, "invalid_request", f"Expected {', '.join(sorted(fields))}")
        run_id, instruction, observation_id, timeout = (body[key] for key in (
            "request_id", "instruction", "observation_id", "timeout_s"))
        if (not isinstance(run_id, str) or not re.fullmatch(RUN_ID, run_id)
                or not isinstance(instruction, str) or not 1 <= len(instruction) <= 500
                or not instruction.strip() or any(ord(char) < 32 for char in instruction)
                or not isinstance(observation_id, str) or not re.fullmatch(r"[a-f0-9]{32}", observation_id)
                or type(timeout) is not int or not 1 <= timeout <= STEP_LIMIT_S):
            raise BridgeError(400, "invalid_request", "Invalid run ID, instruction, observation ID or step timeout")
        rtc = body.get("rtc", False)
        fingerprint = (instruction, observation_id, timeout, rtc)
        with self.control:
            self._refresh()
            existing = self.runs.get(run_id)
            if existing:
                if existing.fingerprint not in (None, fingerprint):
                    raise BridgeError(409, "request_conflict", "This run ID was used for a different command")
                return self._describe(run_id)
            if self.closed or self.client_factory is None:
                raise BridgeError(403, "motion_disabled", "EX001 official Client motion is disabled")
            if self.active_id is not None:
                raise BridgeError(409, "device_busy", "An EX001 Client session is active or its stop is unconfirmed")
            started = self.clock()
            batch_deadline = self.batch_deadline if self.batch_deadline is not None else started + BATCH_LIMIT_S
            if batch_deadline - started < 1:
                raise BridgeError(409, "batch_expired", "The EX001 batch motion window has closed")
            admission = self.admissions.get(observation_id)
            if (admission is None or admission[0] != self.generation
                    or started - admission[1] > OBSERVATION_ADMISSION_S):
                raise BridgeError(409, "stale_observation", "A new admissible EX001 observation is required")
            client = self.client_factory()
            duration = min(timeout, batch_deadline - started)
            try:
                client.start(instruction, run_id, timeout=duration, rtc=rtc)
            except (ValueError, RuntimeError, OSError) as exc:
                # Launch postconditions are inspected even when setup raises after spawn.
                if not client.process_stopped:
                    self.runs[run_id] = Run(instruction, fingerprint, started + duration, client,
                                            "error", False, "Client startup stop could not be confirmed")
                    self.latest_id = self.active_id = run_id
                    self.batch_deadline = batch_deadline
                    self.generation += 1
                    self.admissions.clear()
                    return self._describe(run_id)
                LOG.warning("EX001 Client launch rejected (%s): %s", type(exc).__name__, exc)
                raise BridgeError(409, "launch_failed", "EX001 Client launch failed; inspect bridge logs") from None
            self.batch_deadline = batch_deadline
            self.runs[run_id] = Run(instruction, fingerprint, started + duration, client)
            self.latest_id = self.active_id = run_id
            self.generation += 1
            self.admissions.clear()
            return self._describe(run_id)

    def _stop(self, run_id):
        run = self.runs.get(run_id)
        if run is None:
            # Reserve the ID so a start delayed in transit cannot run after this stop.
            self.runs[run_id] = Run("", None, state="cancelled", stop_confirmed=True)
        elif self.active_id == run_id:
            try:
                run.client.stop()
            except TimeoutError as exc:
                self._end(run, "timed_out", str(exc))
            except (RuntimeError, OSError) as exc:
                self._end(run, "error", str(exc))
            else:
                self._end(run, "stopped")
        return self._describe(run_id)

    def stop(self, run_id):
        with self.control:
            return self._stop(run_id)

    def close(self):
        with self.control:
            self.closed = True
            if self.active_id:
                return self._stop(self.active_id)
        return None

    def _sample(self, directory, stationary, timeout):
        deadline = self.clock() + timeout
        first = self.observer.capture(directory, timeout=timeout)
        if not stationary:
            return first, None
        time.sleep(0.15)
        remaining = deadline - self.clock()
        if remaining <= 0:
            raise TimeoutError("EX001 stationary observation exceeded its deadline")
        latest = self.observer.capture(directory, timeout=remaining)
        return latest, arms_stationary(first["arms"], latest["arms"])

    def observe(self, body, *, can_control):
        run_id, stationary = body.get("run_id"), body.get("stationary", False)
        if (body.keys() - {"run_id", "stationary"} or type(stationary) is not bool
                or ("run_id" in body and (not isinstance(run_id, str) or not re.fullmatch(RUN_ID, run_id)))
                or (not can_control and stationary)):
            raise BridgeError(400, "invalid_observation", "Invalid EX001 observation request")
        with self.control:
            self._refresh()
            active, latest = self.active_id, self.latest_id
            generation = self.generation
            if run_id is not None and run_id not in self.runs:
                raise BridgeError(404, "run_not_found", "No such EX001 run")
            if run_id is not None and run_id != (active or latest):
                raise BridgeError(409, "run_changed", "Observation cannot be attributed to that EX001 run")
            if stationary and active is not None:
                raise BridgeError(409, "stop_required", "Confirm the Client stop before checking stationary arms")
        # Do not hold the motion lock across SDK calls; stop remains available during capture.
        wait = MONITOR_CAPTURE_LIMIT_S if can_control else 0
        if not self.capture.acquire(timeout=wait):
            raise BridgeError(503, "capture_busy", "An EX001 SDK capture is already in progress")
        try:
            if can_control:
                snapshot, stable = self._sample(self.capture_root, stationary, OBSERVATION_LIMIT_S)
                images = self._images(snapshot)
            else:
                with tempfile.TemporaryDirectory(dir=self.capture_root) as temporary:
                    snapshot, stable = self._sample(temporary, stationary, MONITOR_CAPTURE_LIMIT_S)
                    images = self._images(snapshot)
            observed = self.clock()
        except TimeoutError:
            raise BridgeError(504, "capture_timeout", "EX001 SDK could not capture fresh synchronized evidence") from None
        except (OSError, RuntimeError, ValueError) as exc:
            LOG.warning("EX001 SDK capture failed (%s): %s", type(exc).__name__, exc)
            raise BridgeError(503, "capture_failed", "EX001 SDK capture failed; inspect bridge logs") from None
        finally:
            self.capture.release()
        with self.control:
            self._refresh()
            same_generation = generation == self.generation
            if not same_generation and (run_id is not None or stationary):
                raise BridgeError(409, "run_changed", "The Client state changed during capture")
            admissible = (can_control and same_generation and self.active_id is None
                          and (latest is None or (run_id == latest and stable is True)))
            if admissible:
                self.admissions[snapshot["id"]] = (generation, observed)
                if len(self.admissions) > MAX_OBSERVATIONS:
                    self.admissions.pop(next(iter(self.admissions)))
        snapshot.update(images=images, stationary=stable,
                        run_id=(active or latest) if same_generation else None, admissible=admissible)
        return {"ok": True, "observation": snapshot}

    @staticmethod
    def _images(snapshot):
        images = {}
        for camera in ("front", "left_wrist", "right_wrist"):
            with Path(snapshot["images"][camera]).open("rb") as frame:
                payload = frame.read(MAX_JPEG_BYTES + 1)
            if len(payload) > MAX_JPEG_BYTES or not payload.startswith(b"\xff\xd8") or not payload.endswith(b"\xff\xd9"):
                raise ValueError(f"Invalid or oversized {camera} JPEG")
            images[camera] = base64.b64encode(payload).decode("ascii")
        return images


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def log_message(self, fmt, *args):
        LOG.debug(fmt, *args)

    def _role(self):
        header = self.headers.get("Authorization", "").encode()
        if hmac.compare_digest(header, self.server.control_token):
            return "control"
        if self.server.monitor_token and hmac.compare_digest(header, self.server.monitor_token):
            return "monitor"
        raise BridgeError(401, "unauthorized", "An EX001 bridge bearer token is required")

    def _body(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 1 <= length <= 4096 or self.headers.get_content_type() != "application/json":
                raise ValueError
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError
        except (ValueError, UnicodeError, TimeoutError):
            raise BridgeError(400, "invalid_json", "Send a small JSON object") from None
        return body

    def _dispatch(self):
        role = self._role()
        bridge = self.server.bridge
        route = RUN_PATH.fullmatch(self.path)
        if self.command == "GET":
            if self.path == "/v1/status":
                return bridge.status()
            if route and not route[2]:
                return bridge.status(route[1])
        if self.command == "POST":
            if self.path == "/v1/observe":
                return bridge.observe(self._body(), can_control=role == "control")
            if self.path == "/v1/runs" or (route and route[2]):
                if role != "control":
                    raise BridgeError(403, "read_only", "The monitor token cannot start or stop EX001 motion")
                body = self._body()
                if self.path == "/v1/runs":
                    return bridge.start(body)
                if body:
                    raise BridgeError(400, "invalid_request", "Use an empty JSON object to stop")
                return bridge.stop(route[1])
        raise BridgeError(404, "route_not_found", "No such EX001 bridge route")

    def _handle(self):
        status = 200
        try:
            reply = self._dispatch()
        except BridgeError as exc:
            status = exc.status
            reply = {"ok": False, "code": exc.code, "error": str(exc)}
        except Exception:
            LOG.exception("EX001 request failed")
            status = 500
            reply = {"ok": False, "code": "internal_error", "error": "EX001 bridge request failed"}
        payload = json.dumps(reply, allow_nan=False).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        except (ConnectionError, TimeoutError):
            LOG.debug("EX001 caller disconnected")

    do_GET = do_POST = _handle


def _token(value):
    if not 16 <= len(value) <= 512 or not value.isascii() or any(not 33 <= ord(c) <= 126 for c in value):
        raise ValueError("Use distinct EX001 bridge tokens of at least 16 printable ASCII characters")
    return b"Bearer " + value.encode()


def serve(bridge, control_token, monitor_token, port):
    """Create the bridge HTTP listener on IPv4 loopback."""
    control = _token(control_token)
    monitor = _token(monitor_token) if monitor_token else None
    if control == monitor:
        raise ValueError("EX001 control and monitor tokens must be distinct")
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.bridge, server.control_token, server.monitor_token = bridge, control, monitor
    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--data-root", type=Path, default=Path(__file__).parent / "var" / "ex001")
    parser.add_argument("--remaining-seconds", type=int,
                        help="Begin the batch countdown at bridge startup with 1–480 seconds remaining")
    parser.add_argument("--env-stdin", action="store_true", help="Read the desktop configuration as one JSON line")
    args = parser.parse_args()
    if args.remaining_seconds is not None and not 1 <= args.remaining_seconds <= BATCH_LIMIT_S:
        parser.error("--remaining-seconds must be 1–480")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    os.umask(0o077)
    try:
        if args.env_stdin:
            allowed = {"XR_EX001_SDK_SERVER", "XR_EX001_CLIENT_TOKEN", "XR_EX001_MONITOR_TOKEN",
                       "XR_EX001_ENABLE_MOTION", "XR_EX001_EMBODIMENT", "WALLX_MODEL_ADDRESS", "WALLX_API_KEY"}
            values = json.loads(sys.stdin.buffer.readline(16385))
            if (not isinstance(values, dict) or not values.keys() <= allowed
                    or not all(isinstance(value, str) and "\0" not in value for value in values.values())):
                raise ValueError("Invalid EX001 bridge configuration")
            os.environ.update(values)
        observer = SDK(server=os.environ.get("XR_EX001_SDK_SERVER", ""))
        directory = args.data_root / uuid4().hex
        factory = None
        if os.environ.get("XR_EX001_ENABLE_MOTION") == "1":
            embodiment = os.environ.get("XR_EX001_EMBODIMENT")
            if sys.platform != "linux" or embodiment not in SUPPORTED_EMBODIMENTS:
                raise ValueError("Enable motion inside the official Linux Client container with the confirmed G/H embodiment")
            if not os.environ.get("WALLX_MODEL_ADDRESS") or not os.environ.get("WALLX_API_KEY"):
                raise ValueError("Set the competition Wall-X address and key in the Client container")
            factory = lambda: Client(embodiment=embodiment, log_dir=directory / "client")
        bridge = Bridge(observer, factory, directory, remaining_seconds=args.remaining_seconds)
        server = serve(bridge, os.environ.get("XR_EX001_CLIENT_TOKEN", ""),
                       os.environ.get("XR_EX001_MONITOR_TOKEN"), args.port)
    except (OSError, ValueError) as exc:
        parser.exit(2, f"{exc}\n")

    def interrupt(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    def stop_on_disconnect():
        # The desktop leaves its SSH stdin open for the lifetime of this run.
        while sys.stdin.buffer.read(1):
            pass
        os.kill(os.getpid(), signal.SIGTERM)

    with server:
        LOG.info("EX001 bridge listening on http://127.0.0.1:%s", server.server_port)
        try:
            if args.env_stdin:
                threading.Thread(target=stop_on_disconnect, daemon=True).start()
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stopped = bridge.close()
            if stopped and not stopped["stop_confirmed"]:
                LOG.error("Official EX001 Client stop could not be confirmed")
                return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
