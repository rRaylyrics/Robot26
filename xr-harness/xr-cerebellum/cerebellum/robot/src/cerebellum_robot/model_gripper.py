"""Explicit source-model gripper calibration shared by Read and Write paths.

A model's source-embodiment opening endpoints are not checkpoint statistical
extrema or a target device's command range. Keep that source contract with the model profile and convert to
or from each target's declared normalized opening. Endpoint saturation requires
an explicit checkpoint policy; the default preserves out-of-range predictions.
"""
import math

from .vla_profile import VLAProfileError


def calibration_from_rap_states(capabilities, instances, *, unit):
    """Resolve an explicitly selected model-source embodiment's opening scale.

    A normalizer's extrema (and especially its rotation indices) are not physical
    open/closed endpoints. Use the source robot's declared State convention.
    Target robot conversion is still resolved independently from its own RAP.
    """
    arms = []
    for instance in instances:
        matches = [cap for cap in capabilities if cap.get('instance_id') == instance
                   and cap.get('capability') == 'state']
        if len(matches) != 1:
            raise VLAProfileError(f'{instance}: requires exactly one declared source arm state')
        semantics = matches[0].get('definition', {}).get('semantics', {})
        if (semantics.get('gripper_unit') != unit
                or semantics.get('gripper_semantics') != 'opening; 0=closed, maximum=open'):
            raise VLAProfileError(f'{instance}: source gripper unit/opening convention is not declared')
        limits = semantics.get('gripper_range')
        if not isinstance(limits, list) or len(limits) != 2 or limits[0] != 0:
            raise VLAProfileError(f'{instance}: source gripper opening range is not declared')
        arms.append({'closed': limits[0], 'open': limits[1]})
    return validate_calibration({'encoding': 'linear_opening', 'direction': 'positive_opens', 'arms': arms})


def validate_calibration(value):
    if not isinstance(value, dict) or not {'encoding', 'direction', 'arms'} <= set(value) or set(value) - {'encoding', 'direction', 'arms', 'out_of_range'}:
        raise VLAProfileError('gripper_calibration requires encoding, direction and arms')
    if value['encoding'] != 'linear_opening' or value['direction'] != 'positive_opens':
        raise VLAProfileError('gripper_calibration must declare linear_opening / positive_opens')
    if not isinstance(value['arms'], list) or len(value['arms']) != 2:
        raise VLAProfileError('gripper_calibration.arms must contain left and right endpoints')
    policy = value.get('out_of_range', 'reject')
    if policy not in ('reject', 'saturate'):
        raise VLAProfileError('gripper_calibration.out_of_range must be reject or saturate')
    arms = []
    for index, arm in enumerate(value['arms']):
        if not isinstance(arm, dict) or set(arm) != {'closed', 'open'}:
            raise VLAProfileError(f'gripper_calibration.arms[{index}] requires closed and open')
        endpoints = []
        for key in ('closed', 'open'):
            number = arm[key]
            if isinstance(number, bool) or not isinstance(number, (int, float)) or not math.isfinite(number):
                raise VLAProfileError(f'gripper_calibration.arms[{index}].{key} must be finite')
            endpoints.append(float(number))
        if endpoints[1] <= endpoints[0]:
            raise VLAProfileError(f'gripper_calibration.arms[{index}] must have open > closed')
        arms.append(dict(zip(('closed', 'open'), endpoints)))
    result = {'encoding': 'linear_opening', 'direction': 'positive_opens', 'arms': arms}
    if 'out_of_range' in value:
        result['out_of_range'] = policy
    return result


def normalized_to_native(value, arm):
    return arm['closed'] + (float(value) * (arm['open'] - arm['closed']))


def native_to_normalized(value, arm):
    return (float(value) - arm['closed']) / (arm['open'] - arm['closed'])
