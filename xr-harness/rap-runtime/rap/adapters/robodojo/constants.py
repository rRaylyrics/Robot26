"""Shared names without RAP/protobuf/Isaac dependencies.

Published entities are named by kind and ordinal (``arm1``, ``gripper1``,
``camera.wrist1``); the physical side is declared in device semantics, never in
the instance ID.  Native RoboDojo asset names still use ``left``/``right`` and
are kept internal to this adapter.
"""
CAPTURE_HZ = 25
# Keep fresh snapshots available between actions without running a second 25 Hz render loop.
IDLE_CAPTURE_PERIOD_S = 0.4
TRACK_POSITION_ERROR_M = 0.08
TRACK_ROTATION_ERROR_RAD = 0.4
TRACK_LOSS_STEPS = 3

#: Native simulator arm names (asset/robot lookup only).
SIDES = ("left", "right")
#: Published arm entities, in native side order.
ARMS = ("arm1", "arm2")
SIDE_OF_ARM = dict(zip(ARMS, SIDES))
ARM_OF_SIDE = dict(zip(SIDES, ARMS))

#: Published camera entities -> native camera names.
CAMERAS = {"camera.front": "cam_head", "camera.wrist1": "cam_left_wrist",
           "camera.wrist2": "cam_right_wrist"}
CAMERA_SIDE = {"camera.wrist1": "left", "camera.wrist2": "right"}
CAMERA_MOUNT = {"camera.front": "head", "camera.wrist1": "wrist",
                "camera.wrist2": "wrist"}
CAMERA_VIEW = {"camera.front": "front_view", "camera.wrist1": "left_wrist_view",
               "camera.wrist2": "right_wrist_view"}

#: Published gripper entities -> owning published arm entity.
GRIPPERS = {"gripper1": "arm1", "gripper2": "arm2"}
GRIPPER_OF_ARM = {arm: gripper for gripper, arm in GRIPPERS.items()}


def side_of(instance_id):
    """Native side for a published arm or gripper entity."""
    ident = str(instance_id)
    if ident in SIDE_OF_ARM:
        return SIDE_OF_ARM[ident]
    if ident in GRIPPERS:
        return SIDE_OF_ARM[GRIPPERS[ident]]
    raise ValueError(f"not a declared arm or gripper entity: {instance_id}")


def motion_arms(targets):
    """Resolve declared device ownership; one native side per physical arm.

    Returns native side names because the executor and its measured/goal maps
    are keyed by the RoboDojo asset side.  Published IDs remain the addressing
    contract at the RAP boundary.
    """
    owners = []
    for target in targets:
        ident, capability = target["instance_id"], target["capability"]
        if capability == "set_gripper_position" and ident in GRIPPERS:
            owners.append(SIDE_OF_ARM[GRIPPERS[ident]])
        elif capability in ("move_joints", "move_eef") and ident in ARMS:
            owners.append(SIDE_OF_ARM[ident])
        else:
            raise ValueError("action is not declared on this device")
    if len(owners) != len(set(owners)):
        raise ValueError("arm and gripper targets overlap; use one arm action with gripper for synchronized control")
    return owners


def action_mode(action):
    if "steps" in action:
        raise ValueError("steps is not an action parameter; RAP plans execution duration")
    mode = action.get("mode", "plan")
    return mode
