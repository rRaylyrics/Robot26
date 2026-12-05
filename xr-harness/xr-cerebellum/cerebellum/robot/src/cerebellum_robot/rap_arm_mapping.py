"""Select physical arms for an application role, independent of device IDs."""

import math

from .rap_transport import arm_identity


def is_native_v3(descriptor):
    version = descriptor.get("protocol_version")
    return version == "3" if version else descriptor.get("rpc_service") == "rap.v3.RAP"


def arm_state_identity(cap, device, *, native):
    """Resolve the declared side of a readable arm state."""
    definition = cap.get("definition") or {}
    if (definition.get("kind") != "state"
            or definition.get("access", "read") != "read"
            or (cap.get("capability") != "state"
                and definition.get("profile") != "rap://state/arm/v1")):
        return None, None
    if (native or device) and device.get("type") != "arm":
        return None, None
    side = (device.get("semantics") or {}).get("side")
    declared = (cap.get("parameters") or {}).get("side")
    if native:
        if side is not None and declared is not None and side != declared:
            return None, None
        return None, side if side is not None else declared
    role, legacy_side = arm_identity(cap["instance_id"], definition.get("semantics"))
    return role, side or legacy_side


def role_caps(descriptor, role):
    """Select physical arms for an application role."""
    descriptor = descriptor or {}
    devices = {d['instance_id']: d for d in descriptor.get('rap_devices', [])}
    caps = descriptor.get('rap_capabilities') or []
    native = is_native_v3(descriptor)
    identities = {}
    for cap in caps:
        ident = cap['instance_id']
        _, side = arm_state_identity(cap, devices.get(ident, {}), native=native)
        if side in ('left', 'right'):
            identities[ident] = side
    explicit = (descriptor.get('application_arm_bindings') or {}).get(role)
    selected = {}
    for side in ('left', 'right'):
        candidates = [i for i, s in identities.items() if s == side]
        if explicit is not None:
            ident = explicit.get(side)
            candidates = [ident] if ident in candidates else []
        elif len(candidates) > 1:
            preferred_class = 'haptic' if role == 'master' else 'follower'
            preferred = [i for i in candidates
                         if (devices.get(i, {}).get('semantics') or {}).get('class') == preferred_class]
            if not preferred and not native:
                # Exact legacy aliases are an application migration hint only.
                preferred = [i for i in candidates
                             if arm_identity(i)[0] == role]
            if preferred:
                candidates = preferred
        if len(candidates) == 1:
            selected[candidates[0]] = side
    grouped = {}
    for cap in caps:
        side = selected.get(cap['instance_id'])
        if side is None:
            continue
        definition = cap.get('definition', {})
        name = cap.get('capability')
        if name is None and not native:
            name = 'state' if definition.get('kind') == 'state' else 'follow_trajectory'
        kind = definition.get('kind')
        access = definition.get('access')
        if (kind == 'state' and access not in (None, 'read')
                or kind == 'action' and access not in (None, 'write')):
            continue
        key = (kind, name)
        group = grouped.setdefault(key, {})
        group[side] = None if side in group else cap
    return grouped


def output_caps(descriptor, role):
    groups = role_caps(descriptor, role)
    trajectory = groups.get(("action", "follow_trajectory"), {})
    eef = groups.get(("action", "move_eef"), {})
    return {side: trajectory.get(side) or eef.get(side) for side in ("left", "right")}


def gripper_caps(descriptor, role="slave"):
    states = role_caps(descriptor, role).get(("state", "state"), {})
    devices = {d["instance_id"]: d for d in (descriptor or {}).get("rap_devices", [])}
    result = {}
    for side, state in states.items():
        if not state:
            continue
        arm = state["instance_id"]
        candidates = [c for c in descriptor.get("rap_capabilities", [])
                      if c.get("capability") == "set_gripper_position"
                      and c.get("definition", {}).get("kind") == "action"
                      and c["definition"].get("access", "write") == "write"
                      and (c["instance_id"] == arm or
                           (devices.get(c["instance_id"], {}).get("type") == "gripper"
                            and devices[c["instance_id"]].get("parent_id") == arm))]
        if len(candidates) == 1:
            result[side] = candidates[0]
    return result


def gripper_range(descriptor, state):
    ident = state["instance_id"]
    for cap in [state, *(descriptor.get("rap_capabilities") or [])]:
        if cap["instance_id"] == ident:
            bounds = cap.get("definition", {}).get("semantics", {}).get("gripper_range")
            if (isinstance(bounds, list) and len(bounds) == 2
                    and all(isinstance(v, (int, float)) and not isinstance(v, bool)
                            and math.isfinite(v) for v in bounds) and bounds[1] > bounds[0]):
                return bounds
    semantics = state.get("definition", {}).get("semantics", {})
    if (semantics.get("gripper_unit") == "normalized_0_1"
            or semantics.get("gripper_normalization") == (
                "official normalized gripper target: 0 closed, 1 open; "
                "the official action manager maps it to its raw joint range")):
        return [0, 1]
    return None


def command_pose_field(state, action):
    """Feedback for the addressed command tool, never an inferred TCP offset.

    Official X2Real publishes measured EE and TCP together, but its world
    action manager commands the TCP. Keep this versioned compatibility rule at
    the protocol boundary; do not equate the two tools or guess a calibration.
    """
    definition = (action or {}).get("definition", {})
    semantics = definition.get("semantics", {})
    declared = semantics.get("feedback_pose_field")
    if declared is not None:
        if declared not in ("end_pose", "tcp_pose"):
            raise ValueError("unsupported RAP command feedback pose field")
        return declared
    profiles = {f"rap://x2real/official/{side}/{name}/v{version}"
                for side in ("left", "right") for name, versions in (
                    ("move_eef", (2,)), ("follow_trajectory", (2, 3, 4))) for version in versions}
    if definition.get("profile") in profiles:
        return "tcp_pose"
    return "end_pose"


def measured_pose(value, field="end_pose"):
    pose = value.get(field)
    if (not isinstance(pose, (list, tuple)) or len(pose) != 7
            or not all(isinstance(v, (int, float)) and not isinstance(v, bool)
                       and math.isfinite(v) for v in pose)):
        raise ValueError(f"RAP command tool requires a measured {field} in the same state sample")
    norm = math.sqrt(sum(v*v for v in pose[3:]))
    if not .9 <= norm <= 1.1:
        raise ValueError(f"RAP returned invalid {field} quaternion")
    return list(pose[:3]) + [v/norm for v in pose[3:]]
