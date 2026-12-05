"""RoboDojo calibrated-policy mapping; preserve native plan/track completion."""
from ..common.policy import PolicySpec


def native_frame(owner):
    return 'environment_world'


def encode(value, gripper, completion, options):
    options['target_pose'] = value
    if gripper is not None:
        options['gripper'] = gripper
    options['completion'] = completion if options.get('mode', 'plan') == 'plan' else 'commands_sent'
    return options


POLICY = PolicySpec(
    motion_name='move_eef',
    execution_schema=dict(type='object', properties={'mode': {'enum': ['plan', 'track']}},
                          required=[], additionalProperties=False),
    execution_template={'mode': 'plan'}, native_frame=native_frame, encode=encode)


def opening_interface(native):
    from ..common.opening import OpeningAdapter, OpeningMap
    from .constants import ARMS, GRIPPER_OF_ARM
    facts = native.worker.info.get('gripper_opening_maps')
    if not facts:
        raise ValueError('RoboDojo worker must provide loaded gripper travel calibration')
    maps = {}
    for arm in ARMS:
        mapping = OpeningMap(**facts[arm])
        maps[arm] = maps[GRIPPER_OF_ARM[arm]] = mapping
    return OpeningAdapter(native, maps, ARMS)
