"""Negotiate declared public EE model profiles before any device write."""
from collections import OrderedDict
import hashlib
import threading
import time

from .action_public import GRIPPER_MAX
from .action_binding import model_state, source_embodiment

_routes = OrderedDict()
_lock = threading.Lock()


def _profile_rejected(exc):
    from websockets.exceptions import ConnectionClosedError
    while exc is not None:
        if isinstance(exc, ConnectionClosedError) and getattr(exc.rcvd, "code", None) == 1011:
            return True
        if getattr(exc, "service_code", None) == "unsupported_embodiment":
            return True
        exc = exc.__cause__
    return False


def infer_bound_public(infer, *, binding, state, unified_options, **kwargs):
    requested = (unified_options or {}).get("embodiment") or "auto"
    native = source_embodiment(requested, binding)
    candidates = [native]
    if requested == "auto":
        candidates.extend(profile for profile in binding.get('compatible_embodiments', ()) if profile != native)
    # A negotiation is local to a service, credential, device incarnation and episode.
    # Guided prefixes must stay in the profile selected for that connection scope.
    arms = binding["arms"]
    episodes = tuple((arms[s].get("body_reference") or {}).get("episode_id") for s in ("left", "right"))
    if binding.get("compatible_embodiments") and (not episodes[0] or episodes[0] != episodes[1]
            or not all((arm.get("body_reference") or {}).get("eef_to_tcp") for arm in arms.values())):
        raise ValueError("model conversion requires a common episode and measured EE/TCP transforms")
    key = (kwargs["uri"], hashlib.sha256((kwargs.get("api_key") or "").encode()).digest(),
           binding.get("runtime_id"), binding.get("boot_id"), kwargs.get("connection_scope"),
           kwargs.get("public_history_scope"), episodes, tuple(candidates))
    previous = kwargs.get("prev_action_chunk") is not None
    started = time.monotonic()
    if len(candidates) > 1:
        with _lock:
            cached = _routes.get(key)
            if cached and (previous or started - cached[1] < 300):
                candidates.remove(cached[0])
                candidates.insert(0, cached[0])
            elif previous:
                raise ValueError("RTC prefix has no negotiated model profile; start with a new observation")
    if previous:
        candidates = candidates[:1]
    failure = None
    for index, profile in enumerate(candidates):
        call = dict(kwargs)
        if index:
            remaining = float(kwargs.get("timeout_s", 60)) - (time.monotonic() - started)
            if remaining < .1:
                raise failure
            call["timeout_s"] = remaining
        observed = model_state(dict(state), binding, GRIPPER_MAX[profile], embodiment=profile)
        try:
            result = infer(state=observed, unified_options={**(unified_options or {}), "embodiment": profile}, **call)
        except Exception as exc:
            if index == len(candidates) - 1 or not _profile_rejected(exc):
                raise
            failure = exc
            continue
        result["source_embodiment"] = profile
        if binding.get("compatible_embodiments"):
            result["embodiment_mapping"] = dict(device=binding["model_embodiment"], wire=profile,
                pose_reference="embodiment_body", tool_reference="native_ee",
                model_gripper_range=[0, GRIPPER_MAX[profile]],
                device_gripper_range=list(arms["left"]["command_range"]))
        if requested == "auto" and binding.get("compatible_embodiments"):
            with _lock:
                _routes[key] = (profile, time.monotonic())
                _routes.move_to_end(key)
                if len(_routes) > 128:
                    _routes.popitem(last=False)
        return result
