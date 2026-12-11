import copy

from harness_protocol import ProtocolError


def process_observation(request, *, planner=None):
    payload = copy.deepcopy(request)
    if any(key in payload for key in ("use_rtc", "prev_action_chunk", "inference_delay")):
        raise ProtocolError("this example uses sync inference without RTC")
    if payload.get("normalization") != "provided":
        raise ProtocolError("normalization must be provided")
    instruction = payload.get("instruction")
    if not isinstance(instruction, str) or not instruction.strip():
        raise ProtocolError("instruction must be a non-empty string")
    payload["instruction"] = instruction.strip()
    if planner is not None:
        payload["instruction"] = planner.plan(payload).instruction
    return payload
