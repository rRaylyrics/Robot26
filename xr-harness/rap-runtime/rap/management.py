"""Registered robot stop, planning and environment capabilities.

Business semantics live here and in the existing Runtime, not in RPC dispatch.
"""
import asyncio
import time

from google.protobuf.json_format import ParseDict

from .io import Binding, error, object_schema
from .model import dictionary, struct
from .protocol import rap_pb2 as pb


def sample_frame(target, value, sequence=1):
    stamp = time.time_ns()
    return pb.DataFrame(sequence=sequence, emitted_at_unix_ns=stamp, samples=[pb.Sample(
        target=target, values=struct(value), timestamp_unix_ns=stamp, clock_id="runtime:unix",
        timestamp_source="computed", encoding="application/json")])


def install(io):
    runtime = io.runtime
    robots = [d.instance_id for d in io.devices if d.type == "robot"]
    if len(robots) != 1:
        raise ValueError("the actuator backend requires exactly one robot device")
    robot = robots[0]
    ids = {d.instance_id for d in io.devices}
    if runtime.env is not None and "environment" in ids:
        raise ValueError("environment is a reserved software entity ID")

    def add(device, name, access, schema, *, read=None, write=None, options=None, detached=False, semantics=None):
        cap = pb.CapabilityInstance(instance_id=device, capability=name, verification="software",
            definition=pb.CapabilityDefinition(profile=f"rap://management/{device}/{name}/v3",
                summary=f"{device} {name}", kind="service", access=access,
                input=struct(schema), output=struct({"type": "object"}),
                read_options=struct(options or object_schema()),
                semantics=struct({"max_rate_hz": 20, "interaction": "request_reply" if access == "write" else "state",
                    "admission": "existing Runtime guards; control requests must reach active operations",
                    **(semantics or {})})))
        io.add(Binding(cap, read=read, write=write, unary=access == "write", detached=detached))

    def polling(call):
        async def read(request):
            sequence = 0
            while True:
                value = await call(dictionary(request.options))
                sequence += 1
                yield sample_frame(request.targets[0], dictionary(value), sequence)
                if request.mode == pb.ONCE:
                    return
                await asyncio.sleep(1 / (request.rate_hz or 5))
        return read

    async def stop(targets, status):
        value = dictionary(targets[0].values)
        return dictionary(await runtime.control(pb.ControlRequest(stop=pb.StopRequest(**value))))

    stop_supported = getattr(runtime.motion, "stop_supported", True)
    if callable(stop_supported):
        stop_supported = stop_supported()
    if stop_supported:
        add(robot, "stop", "write", object_schema({"reason": {"type": "string"}}), write=stop,
            semantics={"scope": "whole primary robot actuator backend; not a hardware emergency stop",
                       "result": "stopped: {}; returns only after backend stop and cleanup",
                       "retry": "same request_id returns original result; a new stop intent needs a new request_id"})

    if callable(getattr(runtime.motion, "plan", None)):
        async def plan(targets, status):
            value = dictionary(targets[0].values)
            nested = [ParseDict(t, pb.WriteTarget()) for t in value["targets"]]
            probe = pb.WriteInput(request_id=status.request_id, sequence=1, targets=nested)
            keys = io.validate(probe, probe, 1)
            if not all(io.bindings[k].motion for k in keys):
                raise error("INVALID_ARGUMENT", "planner requires actuator targets")
            request = pb.PlanRequest(targets=nested,
                                    expected_episode_id=value.get("expected_episode_id", ""))
            return dictionary(await runtime.plan_action(request))
        target_schema = object_schema({"instance_id": {"type": "string"}, "capability": {"type": "string"},
            "values": {"type": "object"}, "expected_binding_digest": {"type": "string"},
            "expected_contract": object_schema({'uri': {'type': 'string'}, 'digest': {'type': 'string'}}, ['uri', 'digest'])},
            ["instance_id", "capability", "values"])
        add(robot, "plan", "write", object_schema({"targets": {"type": "array", "minItems": 1, "items": target_schema},
            "expected_episode_id": {"type": "string"}}, ["targets"]), write=plan)

    if runtime.env is None:
        return
    io.devices.append(pb.Device(instance_id="environment", type="environment"))
    async def description(options):
        return await runtime.env_read("describe_env")
    async def state(options):
        return await runtime.env_state(options.get("include_score", False))
    async def reset(targets, status):
        value = dictionary(targets[0].values)
        request = ParseDict({**value, "request_id": status.request_id}, pb.EnvResetRequest())
        return dictionary(await runtime.reset_env(request))
    add("environment", "description", "read", object_schema(), read=polling(description))
    add("environment", "state", "read", object_schema(), read=polling(state),
        options=object_schema({"include_score": {"type": "boolean"}}))
    add("environment", "reset", "write", object_schema({"seed": {"type": "integer", "minimum": 0},
        "task": {"type": "string"}, "expected_episode_id": {"type": "string"},
        "options": {"type": "object"}}), write=reset, detached=True,
        semantics={"disconnect": "continues to completion; retry same request_id for the original result",
                   "options_contract": "environment.description returns reset_options; backend validates before mutation"})
    if all(callable(getattr(runtime.env, name, None)) for name in ("start_recording", "stop_recording")):
        async def recording(targets, status):
            enabled = dictionary(targets[0].values)["enabled"]
            return dictionary(await runtime.env_recording("start_recording" if enabled else "stop_recording"))
        add("environment", "recording", "write", object_schema({"enabled": {"type": "boolean"}}, ["enabled"]),
            write=recording, detached=True,
            semantics={"disconnect": "file finalization continues; failed recording does not undo motion"})
