"""Bridge one official robot Client to explicit Codex decisions."""

import asyncio
from dataclasses import dataclass, field
from ipaddress import IPv4Address
import logging
import os
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit
from uuid import uuid4

from dotenv import dotenv_values
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed, WebSocketException

from robot26_protocol import GRIPPER_LIMIT, HORIZON, MAX_FRAME_SIZE
from robot26_protocol import Observation, ProtocolError, arm_reply, pack, unpack


LOG = logging.getLogger(__name__)
DEFAULT_WALLX_ENDPOINT = "wss://maas-api.x2robot.com/v1/vla/wallx"


@dataclass(frozen=True)
class Settings:
    host: str = "127.0.0.1"
    port: int = 8001
    robot_ip: str = "127.0.0.1"
    embodiment: str = "quanta_x1_pro/gripper-g"
    enable_motion: bool = False
    endpoint: str = DEFAULT_WALLX_ENDPOINT
    api_key: str = field(default="", repr=False)
    decision_timeout: float = 45
    prediction_timeout: float = 35
    observation_timeout: float = 20

    @classmethod
    def from_env(cls):
        values = dotenv_values(Path(__file__).with_name(".env"), interpolate=False) | os.environ
        host = IPv4Address(values.get("ROBOT26_HOST") or cls.host)
        configured_ip = values.get("ROBOT26_ROBOT_IP")
        if not host.is_loopback and not configured_ip:
            raise ValueError("Set ROBOT26_ROBOT_IP when listening on a LAN address.")
        robot_ip = IPv4Address(configured_ip or cls.robot_ip)
        port = int(values.get("ROBOT26_PORT") or cls.port)
        if not 1 <= port <= 65535:
            raise ValueError("ROBOT26_PORT must be between 1 and 65535.")
        embodiment = values.get("ROBOT26_EMBODIMENT") or cls.embodiment
        if embodiment not in GRIPPER_LIMIT:
            raise ValueError("ROBOT26_EMBODIMENT must match a supported Wall-X embodiment.")
        enable_motion = (values.get("ROBOT26_ENABLE_MOTION") or "false").lower()
        if enable_motion not in ("true", "false"):
            raise ValueError("ROBOT26_ENABLE_MOTION must be true or false.")
        endpoint = values.get("WALLX_ENDPOINT") or cls.endpoint
        url = urlsplit(endpoint)
        if not url.hostname or (
            url.scheme != "wss"
            and not (url.scheme == "ws" and url.hostname in ("localhost", "127.0.0.1", "::1"))
        ):
            raise ValueError("WALLX_ENDPOINT must use wss, or ws on loopback for simulation.")
        decision_timeout = float(values.get("ROBOT26_DECISION_SECONDS") or cls.decision_timeout)
        if not 1 <= decision_timeout <= 120:
            raise ValueError("ROBOT26_DECISION_SECONDS must be between 1 and 120.")
        return cls(
            host=str(host),
            port=port,
            robot_ip=str(robot_ip),
            embodiment=embodiment,
            enable_motion=enable_motion == "true",
            endpoint=endpoint,
            api_key=values.get("WALLX_API_KEY") or "",
            decision_timeout=decision_timeout,
        )


class ControlError(RuntimeError):
    """An actionable failure reported by a Codex tool."""


@dataclass
class PendingObservation:
    id: str
    data: Observation
    deadline: float
    command: asyncio.Future
    viewed: bool = False


@dataclass
class Step:
    instruction: str
    result: asyncio.Future


@dataclass
class Session:
    task: asyncio.Task
    id: str = field(default_factory=lambda: uuid4().hex[:12])
    phase: str = "handshake"
    pending: PendingObservation | None = None


async def before_next_frame(operation, next_frame, timeout, timeout_message):
    """Detect robot disconnects or unsynchronized requests while it waits for a reply."""
    operation = asyncio.ensure_future(operation)
    try:
        done, _ = await asyncio.wait(
            (operation, next_frame), timeout=timeout, return_when=asyncio.FIRST_COMPLETED
        )
        if next_frame in done:
            if operation.done() and not operation.cancelled():
                operation.exception()
            next_frame.result()
            raise ProtocolError("Robot Client sent another observation before receiving an action.")
        if operation in done:
            return operation.result()
        raise ProtocolError(timeout_message)
    finally:
        if not operation.done():
            operation.cancel()
            await asyncio.gather(operation, return_exceptions=True)


class RobotBridge:
    def __init__(self, settings):
        self.settings = settings
        self.server = None
        self.session = None
        self.last_event = None
        self.last_dispatch = None
        self.changed = asyncio.Event()
        self.lifecycle = asyncio.Lock()

    def update(self):
        self.changed.set()
        self.changed = asyncio.Event()

    def status(self):
        status = {
            "listening": self.server is not None,
            "motion_enabled": self.settings.enable_motion,
            "bind": f"{self.settings.host}:{self.settings.port}",
            "robot_ip": self.settings.robot_ip,
            "embodiment": self.settings.embodiment,
            "phase": self.session.phase if self.session else "disconnected",
            "last_event": self.last_event,
            "last_dispatch": self.last_dispatch,
        }
        if self.session and self.session.phase == "waiting_for_codex" and self.session.pending:
            status["decision_seconds_left"] = max(
                0, round(self.session.pending.deadline - monotonic(), 1)
            )
        return status

    async def listen(self):
        async with self.lifecycle:
            if self.server is None:
                if not self.settings.api_key:
                    raise ControlError("Set WALLX_API_KEY in Robot26/.env, then restart the MCP server.")
                try:
                    self.server = await serve(
                        self.handle_robot,
                        self.settings.host,
                        self.settings.port,
                        origins=[None],
                        max_size=MAX_FRAME_SIZE,
                        compression=None,
                        close_timeout=1,
                    )
                except OSError as exc:
                    raise ControlError(
                        f"Could not listen on {self.settings.host}:{self.settings.port}. "
                        "Check the local IP and whether another Robot26 chat is listening."
                    ) from exc
                self.last_event = "Waiting for the official Robot Client."
                self.update()
            return self.status()

    async def stop(self):
        async with self.lifecycle:
            if self.server is not None:
                server, self.server = self.server, None
                if self.session:
                    self.session.task.cancel("Stopped by Codex.")
                server.close()
                self.update()
                await server.wait_closed()
            self.last_event = "Listener stopped. Check the robot for any action already sent."
            self.update()
            return self.status()

    async def observe(self, wait_seconds):
        async with asyncio.timeout(wait_seconds):
            while True:
                if self.server is None:
                    raise ControlError("Call robot_listen before requesting an observation.")
                session = self.session
                pending = session.pending if session else None
                if pending and not pending.command.done() and monotonic() < pending.deadline:
                    frames = await asyncio.to_thread(pending.data.previews)
                    if session.pending is pending and not pending.command.done() and monotonic() < pending.deadline:
                        pending.viewed = True
                        return {
                            "observation_id": pending.id,
                            "embodiment": self.settings.embodiment,
                            "decision_seconds_left": round(pending.deadline - monotonic(), 1),
                            "state": pending.data.state,
                        }, frames
                    continue
                await self.changed.wait()

    async def step(self, observation_id, instruction):
        if not self.settings.enable_motion:
            raise ControlError("Motion is disabled. Set ROBOT26_ENABLE_MOTION=true to enable it.")
        instruction = instruction.strip()
        if not instruction or len(instruction) > 300:
            raise ControlError("Provide a single instruction of 1–300 characters.")
        session = self.session
        pending = session.pending if session else None
        if (
            self.server is None
            or pending is None
            or pending.id != observation_id
            or not pending.viewed
            or pending.command.done()
            or monotonic() >= pending.deadline
        ):
            raise ControlError("That observation is unavailable, expired, or used. Call robot_observe.")
        command = Step(instruction, asyncio.get_running_loop().create_future())
        pending.command.set_result(command)
        try:
            result = await asyncio.shield(command.result)
        except asyncio.CancelledError:
            if not command.result.done():
                session.task.cancel("The Codex step call was cancelled.")
            raise
        if "error" in result:
            raise ControlError(result["error"])
        return result

    async def handle_robot(self, robot):
        peer = robot.remote_address
        if self.server is None or not peer or peer[0] != self.settings.robot_ip or self.session:
            await robot.close(code=1008, reason="Robot source IP or session not permitted")
            return
        session = Session(asyncio.current_task())
        self.session = session
        self.last_event = "Robot connected. Waiting for Wall-X metadata."
        self.update()
        reason = "Robot or Wall-X disconnected."
        wallx = None
        try:
            wallx = await connect(
                self.settings.endpoint,
                additional_headers={"Authorization": f"Bearer {self.settings.api_key}"},
                proxy=None,
                max_size=MAX_FRAME_SIZE,
                open_timeout=10,
                close_timeout=1,
                compression=None,
            )
            metadata = await asyncio.wait_for(wallx.recv(), timeout=10)
            hello = unpack(metadata)
            if "error" in hello or not isinstance(hello.get("model"), str):
                raise ProtocolError("Wall-X sent invalid handshake metadata.")
            await robot.send(metadata)
            session.phase = "waiting_for_observation"
            self.update()
            await self.exchange(robot, wallx, session)
        except asyncio.CancelledError as exc:
            reason = str(exc) or "MCP session ended."
            raise
        except ConnectionClosed:
            pass
        except TimeoutError:
            reason = f"Timed out during {session.phase}."
        except ProtocolError as exc:
            reason = str(exc)
        except (WebSocketException, OSError):
            reason = f"WebSocket failure during {session.phase}."
        finally:
            pending = session.pending
            if pending and pending.command.done() and not pending.command.cancelled():
                command = pending.command.result()
                if not command.result.done():
                    suffix = (
                        " An action may have reached the robot. Check the robot before continuing."
                        if session.phase == "sending_action" else ""
                    )
                    command.result.set_result({"error": reason + suffix})
            session.pending = None
            self.session = None
            self.last_event = reason
            self.update()
            LOG.info("Session %s ended: %s", session.id, reason)
            if wallx is None:
                await robot.close()
            else:
                await asyncio.gather(robot.close(), wallx.close())

    async def exchange(self, robot, wallx, session):
        loop = asyncio.get_running_loop()
        frame = await asyncio.wait_for(robot.recv(), timeout=self.settings.observation_timeout)
        number = 0
        while True:
            number += 1
            observation = Observation.read(frame, self.settings.embodiment)
            pending = PendingObservation(
                f"{session.id}:{number}", observation,
                monotonic() + self.settings.decision_timeout, loop.create_future(),
            )
            session.pending = pending
            session.phase = "waiting_for_codex"
            self.update()

            next_frame = asyncio.create_task(robot.recv())
            try:
                command = await before_next_frame(
                    pending.command, next_frame, self.settings.decision_timeout,
                    "Codex decision expired. Restart robot Client inference for a fresh observation.",
                )
                session.phase = "predicting"
                self.update()
                reply = await before_next_frame(
                    self.predict(wallx, observation, command.instruction),
                    next_frame, self.settings.prediction_timeout, "Wall-X prediction timed out.",
                )
                session.phase = "sending_action"
                self.last_dispatch = {
                    "observation_id": pending.id,
                    "instruction": command.instruction,
                    "delivery": "unconfirmed",
                }
                async with asyncio.timeout(3):
                    await robot.send(reply)
                self.last_dispatch = {
                    "observation_id": pending.id,
                    "instruction": command.instruction,
                    "delivery": "sent",
                    "frames": HORIZON,
                    "next": "Call robot_observe to inspect the next camera frames and measured state.",
                }
                command.result.set_result(self.last_dispatch)
                session.pending = None
                session.phase = "waiting_for_observation"
                self.update()
                frame = await asyncio.wait_for(next_frame, timeout=self.settings.observation_timeout)
            finally:
                if not next_frame.done():
                    next_frame.cancel()
                await asyncio.gather(next_frame, return_exceptions=True)

    async def predict(self, wallx, observation, instruction):
        await wallx.send(pack(observation.for_wallx(instruction)))
        return arm_reply(await wallx.recv(), self.settings.embodiment)
