"""Two simulated scalar axes and a synthetic image; no hardware dependencies."""
import base64
import threading
import time
import uuid

from ....model import ActionContext, capability_key, struct
from ....protocol import rap_pb2 as pb

PIXEL = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNgYGAAAAAEAAH2FzhVAAAAAElFTkSuQmCC")


def object_schema(properties, required=()):
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


class MockAdapter:
    def __init__(self):
        self.devices = [pb.Device(instance_id="robot", type="robot"),
                        pb.Device(instance_id="axis1", type="axis", parent_id="robot",
                                  semantics=struct({"side": "left"})),
                        pb.Device(instance_id="axis2", type="axis", parent_id="robot",
                                  semantics=struct({"side": "right"})),
                        pb.Device(instance_id="camera", type="camera", parent_id="robot")]
        self.capabilities = []
        self.positions = {"axis1": 0.0, "axis2": 0.0}
        self.lock = threading.Lock()
        self.executions = self.stops = 0
        self.available = True
        self.env = self
        self.episode_id = uuid.uuid4().hex
        self.steps = 0
        number = {"type": "number", "minimum": -1, "maximum": 1}
        for axis in self.positions:
            self._add(axis, "set_position", "action", object_schema({
                "position": number, "duration_s": {"type": "number", "minimum": .005, "maximum": 5}}, ["position"]),
                object_schema({"completion": {"const": "target_reached"}}, ["completion"]),
                pausable=True, position_unit="normalized")
            self._add(axis, "state", "state", object_schema({}),
                object_schema({"position": number}, ["position"]), max_rate_hz=20, position_unit="normalized")
        self._add("camera", "rgb", "observation", object_schema({}),
            {"type": "string", "contentEncoding": "binary", "contentMediaType": "image/png"},
            encoding="png", synthetic=True, max_rate_hz=20)

    def _add(self, device, name, kind, input_schema, output_schema, **semantics):
        self.capabilities.append(pb.CapabilityInstance(instance_id=device, capability=name,
            resources=[device] if kind == "action" else [],
            dependencies_complete=False,
            verification="simulated", definition=pb.CapabilityDefinition(
                profile=f"rap://example/{kind}/{name}/v2", summary=f"Simulated {device} {name}", kind=kind, access="write" if kind == "action" else "read",
                input=struct(input_schema), output=struct(output_schema), semantics=struct(semantics))))

    def validate(self, targets):
        if len({t["action"].get("duration_s", .02) for t in targets}) != 1:
            raise ValueError("synchronized targets must use the same duration_s")

    def execute(self, targets, context: ActionContext):
        self.executions += 1
        remaining = targets[0]["action"].get("duration_s", .02)
        while remaining > 0:
            context.checkpoint()
            interval = min(.005, remaining)
            context.cancelled.wait(interval)
            remaining -= interval
        context.checkpoint()
        with self.lock:
            for target in targets:
                self.positions[target["instance_id"]] = target["action"]["position"]
            self.steps += 1
        return {"completion": "target_reached"}

    def set_paused(self, context, paused):
        pass  # execute() checks context.paused through checkpoint().

    def stop(self, reason):
        self.stops += 1

    def read(self, targets):
        if not self.available:
            raise RuntimeError("mock device unavailable")
        timestamp = time.time_ns()
        samples = []
        with self.lock:
            for target in targets:
                sample = pb.Sample(target=target, timestamp_unix_ns=timestamp,
                    clock_id="mock:unix", timestamp_source="simulated")
                if target.capability == "state":
                    sample.values.CopyFrom(struct({"position": self.positions[target.instance_id]}))
                else:
                    sample.data, sample.encoding = PIXEL, "png"
                samples.append(sample)
        return samples

    def status(self):
        value = ("available", "") if self.available else ("unavailable", "mock device offline")
        return {capability_key(cap): value for cap in self.capabilities}

    def describe_env(self):
        return {"backend": "mock", "verification": "simulated", "tasks": ["reach_target"],
                "current_task": "reach_target",
                "seeds": [0], "target_position": 0.5, "tolerance": 0.01,
                "position_unit": "normalized", "score_range": [0, 1],
                "score_source": "fraction of axes within tolerance; synthetic example",
                "step_unit": "completed action batch", "step_budget": None,
                "reset_options": {"type": "object", "additionalProperties": False}}

    def _episode(self):
        success = all(abs(value - 0.5) <= 0.01 for value in self.positions.values())
        return {"episode_id": self.episode_id, "task": "reach_target", "seed": 0,
                "steps": self.steps, "success": success, "done": success}

    def get_env_state(self, include_score=False):
        with self.lock:
            state = self._episode()
            if include_score:
                score = sum(abs(value - 0.5) <= 0.01 for value in self.positions.values()) / len(self.positions)
                state["score"] = {"episode_id": self.episode_id, "score": score, "success": score == 1}
            return state

    def reset_env(self, *, seed, task, expected_episode_id, options):
        if options:
            raise ValueError("mock does not support reset options")
        with self.lock:
            if seed not in (None, 0) or task not in ("", "reach_target"):
                raise ValueError("mock supports only seed=0 and task=reach_target")
            if expected_episode_id and expected_episode_id != self.episode_id:
                raise ValueError("expected_episode_id does not match the current episode")
            self.positions = dict.fromkeys(self.positions, 0.0)
            self.steps = 0
            self.episode_id = uuid.uuid4().hex
            return self._episode()

    def close(self):
        pass
