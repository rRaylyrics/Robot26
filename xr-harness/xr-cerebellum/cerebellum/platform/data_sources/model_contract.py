"""Match checkpoint frame/units to RAP declarations for every selection path."""

def model_contract_error(descriptor, vla_option) -> str:
    """Check the selected checkpoint's declared data contract before launch."""
    from collections.abc import Mapping
    from cerebellum_robot.vla_profile import resolve_profile
    try:
        model = resolve_profile({key: vla_option.get(key) for key in ('preset', 'profile')
                                 if vla_option.get(key) is not None})
    except ValueError as exc:
        return str(exc)
    descriptor = descriptor or {}
    native = descriptor.get('native_view') if isinstance(descriptor.get('native_view'), Mapping) else descriptor
    devices_source = native.get('devices')
    if not isinstance(devices_source, (list, tuple)):
        devices_source = native.get('rap_devices') or descriptor.get('rap_devices') or []
    devices = {item.get('instance_id'): item for item in devices_source if isinstance(item, Mapping)}
    capabilities_source = native.get('capabilities')
    if not isinstance(capabilities_source, (list, tuple)):
        capabilities_source = native.get('rap_capabilities') or descriptor.get('rap_capabilities') or []
    caps = [cap for cap in capabilities_source if isinstance(cap, Mapping)
            if cap.get('capability') == 'follow_trajectory'
            and devices.get(cap.get('instance_id'), {}).get('type') == 'arm']
    normalized = ('official normalized gripper target: 0 closed, 1 open; '
                  'the official action manager maps it to its raw joint range')
    if model['pose_reference'] == 'native' and model['gripper_convention'] is None:
        for cap in caps:
            semantics = {**((cap.get('definition') or {}).get('semantics') or {}),
                         **(cap.get('parameters') or {})}
            if semantics.get('gripper_normalization') == normalized:
                return 'normalized target requires an explicit model gripper/frame contract'
        return ''
    if len({cap.get('instance_id') for cap in caps}) < 2:
        return 'model frame requires two declared arm follow_trajectory capabilities'
    for cap in caps:
        key = f"{cap.get('instance_id')}.follow_trajectory"
        definition = cap.get('definition') or {}
        schema = definition.get('input') or {}
        frames = (schema.get('properties') or {}).get('cmd_frame', {}).get('enum') or []
        semantics = {**(definition.get('semantics') or {}), **(cap.get('parameters') or {})}
        if model['pose_reference'] not in frames:
            return f'{key} does not declare model frame {model["pose_reference"]}'
        if model['pose_reference'] == 'init_ee_pose' and semantics.get('policy_init_ee_pose_supported') is not True:
            return f'{key} lacks the same-capture init_ee_pose reset reference'
        if model['gripper_convention'] == 'native':
            if model['gripper_calibration'] is None:
                return 'native checkpoint grippers require explicit source calibration'
            if semantics.get('gripper_normalization') != normalized:
                return f'{key} must declare normalized [0,1] gripper commands'
            if (semantics.get('gripper_closed') != 0 or semantics.get('gripper_open', 0) <= 0):
                return f'{key} lacks native gripper feedback bounds'
    return ''

