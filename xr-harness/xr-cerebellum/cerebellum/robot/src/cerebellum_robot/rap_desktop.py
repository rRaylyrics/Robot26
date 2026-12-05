"""Desktop V3 contract identifiers; all values and bindings stay device-owned.

These identifiers select the platform's existing trajectory presentation. They
do not rewrite remote contracts, schemas, frames, units or wire messages.
"""
STATE_PROFILES = frozenset({
    "rap://state/arm/v1",
    "rap://desktop/state/arm/slave/v1",
    "rap://desktop/state/arm/master/v1",
    "rap://desktop/state/arm/follower/v1",
    "rap://desktop/state/arm/haptic/v1",
})
HOME_PROFILES = frozenset({
    "rap://motion/desktop-four-arm-home/v1",
    "rap://desktop/motion/desktop-four-arm-home/device/v1",
    "rap://desktop/motion/desktop-four-arm-home/device/v2",
})
RGB_PROFILE = "rap://desktop/vision/rgb-image/device/v1"
JOYSTICK_PROFILES = frozenset({
    "rap://input/joystick/v1", "rap://desktop/input/joystick/v1",
})


def action_profiles(names):
    """Exact native profiles accepted by the existing Desktop action adapter."""
    result = {f"rap://motion/{name}/v1" for name in names}
    for name in names:
        roles = ("master", "slave", "haptic", "follower") if name == "arm-ee-trajectory" else ("device",)
        # Automatic recording adds terminal output/lifecycle semantics under
        # a separate public version; its command input remains unchanged.
        versions = (1, 2, 3) if name == "arm-ee-trajectory" else (1, 2)
        result.update(f"rap://desktop/motion/{name}/{role}/v{version}"
                      for role in roles for version in versions)
    return result


HAND_GUIDING_PROFILES = frozenset(action_profiles(("arm-hand-guiding",)))
NATIVE_TELEOP_PROFILES = frozenset({
    "rap://desktop/motion/native-teleoperation/v1",
    "rap://desktop/motion/native-teleoperation/v2",
})
