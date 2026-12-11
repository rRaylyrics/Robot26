"""Bridge one official robot Client to explicit Codex decisions."""

import asyncio
from dataclasses import dataclass, field
from ipaddress import IPv4Address
import logging
import os
from pathlib import Path
from time import monotonic
from uuid import uuid4

from dotenv import dotenv_values
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed, WebSocketException

from robot26_protocol import GRIPPER_LIMIT, HORIZON, MAX_FRAME_SIZE, MAX_PLAN_CHUNKS, MAX_PLAN_SETTLE_CHUNKS
from robot26_protocol import Observation, ProtocolError, arm_increment, hold_actions, pack, plan_specs


LOG = logging.getLogger(__name__)
ROBOT_METADATA = pack({"model": "robot26-codex", "action_horizon": HORIZON})


@dataclass(frozen=True)
class Settings:
    host: str = "127.0.0.1"
    port: int = 8001
    robot_ip: str = "127.0.0.1"
    embodiment: str = "quanta_x1_pro/gripper-g"
    enable_motion: bool = False
    decision_timeout: float = 45
    observation_timeout: float = 20
    preview_px: int = 640
    preview_quality: int = 80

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
            raise ValueError("ROBOT26_EMBODIMENT must match a supported Robot Client embodiment.")
        enable_motion = (values.get("ROBOT26_ENABLE_MOTION") or "false").lower()
        if enable_motion not in ("true", "false"):
            raise ValueError("ROBOT26_ENABLE_MOTION must be true or false.")
        decision_timeout = float(values.get("ROBOT26_DECISION_SECONDS") or cls.decision_timeout)
        if not 1 <= decision_timeout <= 120:
            raise ValueError("ROBOT26_DECISION_SECONDS must be between 1 and 120.")
        preview_px = int(values.get("ROBOT26_PREVIEW_PX") or cls.preview_px)
        if not 256 <= preview_px <= 1024:
            raise ValueError("ROBOT26_PREVIEW_PX must be between 256 and 1024.")
        preview_quality = int(values.get("ROBOT26_PREVIEW_QUALITY") or cls.preview_quality)
        if not 40 <= preview_quality <= 95:
            raise ValueError("ROBOT26_PREVIEW_QUALITY must be between 40 and 95.")
        return cls(
            host=str(host),
            port=port,
            robot_ip=str(robot_ip),
            embodiment=embodiment,
            enable_motion=enable_motion == "true",
            decision_timeout=decision_timeout,
            preview_px=preview_px,
            preview_quality=preview_quality,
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
    frame: bytes
    motion: dict
    result: asyncio.Future


@dataclass
class Plan:
    """An ordered queue of chunks answered automatically as each observation arrives."""

    specs: list
    started: float
    index: int = 0
    results: list = field(default_factory=list)
    error: str | None = None
    finished: asyncio.Future | None = None


@dataclass
class Session:
    task: asyncio.Task
    id: str = field(default_factory=lambda: uuid4().hex[:12])
    phase: str = "handshake"
    pending: PendingObservation | None = None
    plan: Plan | None = None


async def wait_for_step(pending, next_frame):
    """Detect robot disconnects or unsynchronized requests while it waits for a reply."""
    try:
        done, _ = await asyncio.wait(
            (pending.command, next_frame),
            timeout=max(0, pending.deadline - monotonic()),
            return_when=asyncio.FIRST_COMPLETED,
        )
        if next_frame in done:
            next_frame.result()
            raise ProtocolError("Robot Client sent another observation before receiving an action.")
        if pending.command in done:
            return pending.command.result()
        raise ProtocolError("Codex decision expired. Restart robot Client inference for a fresh observation.")
    finally:
        if not pending.command.done():
            pending.command.cancel()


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
        plan = self.session.plan if self.session else None
        if plan is not None:
            status["plan"] = {
                "chunks": len(plan.specs),
                "dispatched": len(plan.results),
                "remaining": max(0, len(plan.specs) - plan.index),
            }
        return status

    async def listen(self):
        async with self.lifecycle:
            if self.server is None:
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
                    frames = await asyncio.to_thread(
                        pending.data.previews, self.settings.preview_px, self.settings.preview_quality
                    )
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

    def _live_pending(self, observation_id):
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
        return session, pending

    def _command(self, state, spec):
        if spec.get("hold"):
            frame, motion = hold_actions(self.settings.embodiment, state)
        else:
            frame, motion = arm_increment(
                self.settings.embodiment,
                state,
                spec["arm"],
                spec["translation_mm"],
                spec["rotation_deg"],
                spec["gripper_delta"],
            )
        return Step(frame, motion, asyncio.get_running_loop().create_future())

    async def step(
        self, observation_id, arm, translation_mm=(0, 0, 0), rotation_deg=(0, 0, 0), gripper_delta=0,
    ):
        if not self.settings.enable_motion:
            raise ControlError("Motion is disabled. Set ROBOT26_ENABLE_MOTION=true to enable it.")
        session, pending = self._live_pending(observation_id)
        if session.plan is not None:
            raise ControlError("A motion sequence is already running. Wait for robot_execute to return.")
        try:
            command = self._command(
                pending.data.state,
                {
                    "arm": arm,
                    "translation_mm": translation_mm,
                    "rotation_deg": rotation_deg,
                    "gripper_delta": gripper_delta,
                },
            )
        except ProtocolError as exc:
            raise ControlError(str(exc)) from exc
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

    async def execute(self, observation_id, steps, settle_chunks=0, wait_seconds=10):
        """Queue several chunks and answer each following observation without another decision."""
        if not self.settings.enable_motion:
            raise ControlError("Motion is disabled. Set ROBOT26_ENABLE_MOTION=true to enable it.")
        session, pending = self._live_pending(observation_id)
        if session.plan is not None:
            raise ControlError("A motion sequence is already running. Call robot_status or wait for it to return.")
        try:
            specs = plan_specs(steps, settle_chunks)
            command = self._command(pending.data.state, specs[0])
        except ProtocolError as exc:
            raise ControlError(str(exc)) from exc
        plan = Plan(specs, monotonic(), index=1, finished=asyncio.get_running_loop().create_future())
        session.plan = plan
        pending.viewed = True
        pending.command.set_result(command)
        budget = min(50.0, 1.6 * len(specs) + self.settings.observation_timeout + 3)
        deadline = monotonic() + budget
        try:
            try:
                async with asyncio.timeout(budget):
                    await asyncio.shield(plan.finished)
            except TimeoutError:
                plan.error = plan.error or "Timed out waiting for the next chunk to be accepted."
            summary = {
                "motion_chunks": sum(1 for spec in specs if not spec.get("hold")),
                "settle_chunks": sum(1 for spec in specs if spec.get("hold")),
                "dispatched": len(plan.results),
                "elapsed_seconds": round(monotonic() - plan.started, 2),
                "steps": plan.results,
            }
            if plan.error:
                summary["error"] = plan.error
            try:
                state, frames = await self.observe(
                    max(1.0, min(wait_seconds, deadline - monotonic()))
                )
            except (ControlError, TimeoutError):
                summary["observation_error"] = (
                    "The next observation did not arrive. Check robot_status before continuing."
                )
                return {"plan": summary, "status": self.status()}, {}
            return {**state, "plan": summary}, frames
        except asyncio.CancelledError:
            # The agent's tool call was cancelled: let the chunk in flight finish, then stop the queue.
            session.plan = None
            raise
        finally:
            if session.plan is plan:
                session.plan = None

    async def handle_robot(self, robot):
        peer = robot.remote_address
        if self.server is None or not peer or peer[0] != self.settings.robot_ip or self.session:
            await robot.close(code=1008, reason="Robot source IP or session not permitted")
            return
        session = Session(asyncio.current_task())
        self.session = session
        self.last_event = "Robot connected. Waiting for its first observation."
        self.update()
        reason = "Robot disconnected."
        try:
            await robot.send(ROBOT_METADATA)
            session.phase = "waiting_for_observation"
            self.update()
            await self.exchange(robot, session)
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
            plan = session.plan
            if plan is not None and plan.finished is not None and not plan.finished.done():
                suffix = (
                    " An action may have reached the robot. Check the robot before continuing."
                    if session.phase == "sending_action" else ""
                )
                plan.error = reason + suffix
                plan.finished.set_result(None)
            session.plan = None
            session.pending = None
            self.session = None
            self.last_event = reason
            self.update()
            LOG.info("Session %s ended: %s", session.id, reason)
            await robot.close()

    async def exchange(self, robot, session):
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
                plan = session.plan
                if plan is not None and plan.index >= len(plan.specs):
                    session.plan = plan = None
                command = None
                if plan is not None:
                    try:
                        command = self._command(observation.state, plan.specs[plan.index])
                    except ProtocolError as exc:
                        plan.error = str(exc)
                        if not plan.finished.done():
                            plan.finished.set_result(None)
                        session.plan = plan = None
                        self.last_event = f"Motion sequence stopped: {exc}"
                    else:
                        plan.index += 1
                        pending.viewed = True
                        pending.command.set_result(command)
                        session.phase = "sending_action"
                        self.update()
                if command is None:
                    command = await wait_for_step(pending, next_frame)
                    # A plan can be queued while this observation waits for a decision.
                    plan = session.plan
                session.phase = "sending_action"
                dispatch = {"observation_id": pending.id, **command.motion}
                self.last_dispatch = {**dispatch, "delivery": "unconfirmed"}
                async with asyncio.timeout(3):
                    await robot.send(command.frame)
                self.last_dispatch = {
                    **dispatch,
                    "delivery": "sent",
                    "frames": HORIZON,
                    "next": "Call robot_observe to inspect the next camera frames and measured state.",
                }
                command.result.set_result(self.last_dispatch)
                if plan is not None and session.plan is plan:
                    plan.results.append(self.last_dispatch)
                    if plan.index >= len(plan.specs) and not plan.finished.done():
                        plan.finished.set_result(None)
                session.pending = None
                session.phase = "waiting_for_observation"
                self.update()
                frame = await asyncio.wait_for(next_frame, timeout=self.settings.observation_timeout)
            finally:
                if not next_frame.done():
                    next_frame.cancel()
                await asyncio.gather(next_frame, return_exceptions=True)
