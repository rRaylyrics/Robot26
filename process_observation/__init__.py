import copy


def process_observation(request):
    payload = copy.deepcopy(request)
    if any(key in payload for key in ("use_rtc", "prev_action_chunk", "inference_delay")):
        raise ValueError("this example uses sync inference without RTC")
    if payload.get("normalization") != "provided":
        raise ValueError("normalization must be provided")
    instruction = payload.get("instruction")
    if not isinstance(instruction, str) or not instruction.strip():
        raise ValueError("instruction must be a non-empty string")
    payload["instruction"] = instruction.strip()
    return payload
