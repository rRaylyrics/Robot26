"""Select explicitly advertised goal controls without changing legacy RAP defaults."""
import copy
from jsonschema import Draft202012Validator


def agent_capability(capability):
    cap = copy.deepcopy(capability)
    definition = cap['definition']
    semantics = definition.get('semantics', {})
    defaults = semantics.get('agent_action_defaults', {})
    if (definition['kind'] != 'action' or
            not definition.get('profile', '').startswith('rap://robodojo/') or not defaults):
        return cap, {}
    allowed = {'duration_mode': 'auto', 'pose_reference': 'grasp_center',
               'require_gripper_reached': False}
    if not isinstance(defaults, dict) or any(k not in allowed or type(v) is not type(allowed[k]) or v != allowed[k] for k, v in defaults.items()):
        raise ValueError('Unsupported advertised agent action defaults')
    schema = definition['input']
    props = schema['properties']
    for key, value in defaults.items():
        if key not in props:
            raise ValueError('Agent default absent from backend input schema')
        Draft202012Validator(props[key]).validate(value)
        props[key] = {**props[key], 'const': value, 'default': value,
                      'description': 'Fixed by this MCP; sent explicitly to RAP.'}
    if defaults.get('duration_mode') == 'auto':
        props.pop('steps', None)
        semantics.pop('default_steps', None)
        semantics['duration'] = semantics['automatic_duration']
        semantics['execution'] = semantics['automatic_duration']
    if defaults.get('pose_reference') == 'grasp_center':
        definition['input']['properties']['target_pose']['description'] = (
            'Grasp-center TCP in environment_world: metres, XYZ/XYZW. '
            'Read state.tcp_pose for the current control point. state.end_pose retains native EEF. '
            'RAP applies the declared T_eef_tcp then invokes its existing planner.')
        semantics['tool_reference'] = 'grasp_center'
        semantics['coordinate_convention'] = definition['input']['properties']['target_pose']['description']
    if 'require_gripper_reached' in defaults:
        semantics['completion_rules'] = (
            'MCP sends require_gripper_reached=false explicitly: target_reached tests arm arrival. '
            'Finger closure remains a separate measured result. '
            'commands_sent and arm arrival do not establish grasp or task success.')
    return cap, copy.deepcopy(defaults)
