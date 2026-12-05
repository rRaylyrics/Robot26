"""RAP ``State.Read`` operator-handle input.

The unified RAP runtime exposes the master-arm handles as ordinary ``state``
capabilities (``rap://input/joystick/v1``).  This client subscribes to those
targets, derives button rising edges with :class:`adapter_inputs.InputEdges`,
and forwards the same event shape as the legacy Adapter ``StreamInputs`` path.
"""
from __future__ import annotations
from cerebellum_robot.platform_observations import Reader

import math
import threading
import time

import grpc
from google.protobuf.json_format import MessageToDict
from cerebellum_robot.rap_connection import Connection as RapConnection
from cerebellum_robot.rap_desktop import JOYSTICK_PROFILES

from cerebellum_robot.rap_protocol import rap_pb2 as pb

from adapter_inputs import InputEdges

JOYSTICK_PROFILE = "rap://input/joystick/v1"
JOYSTICK_SOURCES = ("left_joystick", "right_joystick")
DEFAULT_RATE_HZ = 100.0


def operator_joystick_targets(descriptor):
    """Return readable joystick targets from a RAP System0 descriptor."""
    targets = []
    for cap in (descriptor or {}).get("rap_capabilities") or []:
        definition = cap.get("definition") or {}
        if (definition.get("profile") not in JOYSTICK_PROFILES
                or definition.get("kind") != "state"
                or cap.get("capability") != "input"):
            continue
        semantics = definition.get("semantics") or {}
        source = semantics.get("source")
        if source not in JOYSTICK_SOURCES:
            instance = str(cap.get("instance_id") or "")
            source = ("left_joystick" if instance.endswith(("left_joystick", "_left_joystick"))
                      else "right_joystick" if instance.endswith(("right_joystick", "_right_joystick"))
                      else None)
        if source is None:
            continue
        targets.append({
            "instance_id": cap["instance_id"],
            "capability": "input",
            "source": source,
        })
    return targets


def choose_operator_input(state, profiles, motion_addr, observation_key):
    """Pure master-first input selection used by the server runtime."""
    master = (state.get("master") or {}).get("system0") or state.get("system0")
    if not master:
        return observation_key(), "none", None, []
    key = (master, motion_addr(master), state.get("updated_at"))
    descriptor = (profiles.get(master) or {}).get("descriptor") or {}
    targets = operator_joystick_targets(descriptor)
    if targets:
        return key, "rap_state", key[1], targets
    # Mixed descriptors may retain legacy metadata. Prefer the declared RAP
    # capability so platform consumers share its managed source; this is not a
    # transport-failure fallback to the old adapter stream.
    if descriptor.get("inputs", {}).get("available"):
        return key, "adapter", key[1], []
    return key, "none", None, []


def _clamp(value, minimum):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(number):
        return 0.0
    return max(minimum, min(1.0, number))


class RapOperatorInputClient:
    """Long-lived RAP State.Read stream for the two master handles."""

    def __init__(self, target, receive, status, neutral, *,
                 rate_hz=DEFAULT_RATE_HZ, debounce_s=0.1):
        self.target, self.receive, self.status, self.neutral = target, receive, status, neutral
        self.rate_hz = max(1.0, min(float(rate_hz), 100.0))
        self.debounce_s = max(0.0, float(debounce_s))
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.call = None
        self.thread = threading.Thread(target=self._run, name="rap-joystick-input", daemon=True)
        self.thread.start()

    def _run(self):
        while not self.stop.is_set():
            key, address, targets = self.target()
            if not address or not targets:
                self.status(False, None)
                self.stop.wait(0.2)
                continue
            sources = {item["instance_id"]: item["source"] for item in targets}
            edges = InputEdges(self.debounce_s)
            sequences = {}
            error = None
            try:
                with grpc.insecure_channel(
                        address,
                        options=(("grpc.max_receive_message_length", 1024 * 1024),)) as channel:
                    call = Reader(address, RapConnection(channel, metrics_peer=address).state).Read(pb.ReadRequest(
                        mode=pb.CONTINUOUS,
                        rate_hz=self.rate_hz,
                        targets=[pb.TargetRef(instance_id=item["instance_id"],
                                              capability=item["capability"])
                                 for item in targets],
                    ))
                    with self.lock:
                        self.call = call
                    self.status(True, None)
                    for frame in call:
                        if self.stop.is_set() or self.target()[0] != key:
                            call.cancel()
                            break
                        for sample in frame.samples:
                            source = sources.get(sample.target.instance_id)
                            if source is None:
                                continue
                            values = MessageToDict(sample.values)
                            buttons = {
                                name: bool((values.get("buttons") or {}).get(name, False))
                                for name in ("joy_button", "sw1", "sw2", "sw3", "sw4")
                            }
                            axes_in = values.get("axes") or {}
                            sequences[source] = sequences.get(source, 0) + 1
                            stamp_ns = int(sample.timestamp_unix_ns or 0)
                            event = edges.consume({
                                "schema_version": 2,
                                "sequence": sequences[source],
                                "source": source,
                                "buttons": buttons,
                                "axes": {
                                    "x": _clamp(axes_in.get("x"), -1.0),
                                    "y": _clamp(axes_in.get("y"), -1.0),
                                    "trigger": _clamp(axes_in.get("trigger"), 0.0),
                                },
                                "timestamp_unix_ms": (stamp_ns // 1_000_000
                                                      if stamp_ns > 0
                                                      else int(time.time() * 1000)),
                                "timestamp_source": (sample.timestamp_source or "unknown")
                                                      if stamp_ns > 0 else "receive_wallclock",
                                "observation_ref": {
                                    "connection": address,
                                    "instance": sample.target.instance_id,
                                    "capability": sample.target.capability,
                                    "frame_id": sample.frame_id,
                                    "clock_id": sample.clock_id,
                                    "timestamp_unix_ns": stamp_ns,
                                    "timestamp_source": sample.timestamp_source,
                                },
                            })
                            if event is not None:
                                self.receive(key, event)
            except Exception as exc:
                error = f"{type(exc).__name__}: RAP joystick input unavailable"
                if self.stop.is_set():
                    break
            finally:
                with self.lock:
                    self.call = None
                self.status(False, error)
                self.neutral()
            self.stop.wait(1.0)

    def close(self):
        self.stop.set()
        with self.lock:
            if self.call is not None:
                self.call.cancel()
        self.thread.join(timeout=2)
