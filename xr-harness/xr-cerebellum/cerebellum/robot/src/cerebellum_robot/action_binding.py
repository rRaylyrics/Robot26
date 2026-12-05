"""Bind body-frame model EE poses to declared RAP observations and command tools."""
from copy import deepcopy
import math
from .rap_arm_mapping import role_caps, output_caps
from .action_public import ROBODOJO_ARX5

NORMALIZED = ('official normalized gripper target: 0 closed, 1 open; '
              'the official action manager maps it to its raw joint range')
OPENING = 'opening; 0=closed, maximum=open'
EE_TOOLS = ('native_ee', 'grasp_center')
DESKTOP = 'teletwin_desktop'
DESKTOP_STATE_PROFILE = 'rap://desktop/state/arm/follower/v1'
DESKTOP_TRAJECTORY_PROFILE = 'rap://desktop/motion/arm-ee-trajectory/follower/'
DESKTOP_TARGET_ERROR = 'TeleTwin Desktop requires paired native follower state and trajectory contracts'
DESKTOP_GRIPPER_ERROR = 'TeleTwin Desktop 夹爪型号未声明，请为此连接显式选择 Desktop G 或 H'


def _normalized_opening(facts):
    return (facts.get('gripper_normalization') == NORMALIZED
            or (facts.get('gripper_unit') == 'normalized_0_1'
                and facts.get('gripper_range') == [0, 1]
                and facts.get('gripper_semantics') == OPENING))


def _needs_spatial_reference(arm):
    return bool(arm.get('model_body_frame')) or arm['reference_frame'] in ('environment_world', 'world')


class PairedState(dict):
    """State selected with the model images by the resident observation owner."""

    def __init__(self, state, transport, sources, description):
        super().__init__(state)
        self.transport = transport
        self.sources = sources
        self.description = description


def bind_observation(transport, state, timeout):
    sources = None
    description = None
    if isinstance(state, PairedState):
        if state.transport is not transport:
            raise ValueError('RAP observation belongs to a different robot connection')
        sources = state.sources
        description = state.description
    binding = transport.action_binding(timeout, sources=sources, observed_description=description)
    if sources is not None:
        actual = {side: instance for side, instance, _ in sources}
        expected = {side: arm['state_instance'] for side, arm in binding['arms'].items()}
        if actual != expected:
            raise ValueError('RAP model observation does not match the declared arm binding')
    return bind_state(binding, state)


def _facts(cap):
    return {**cap.get('definition',{}).get('semantics',{}),**cap.get('parameters',{})}


def descriptor(value):
    native=value.get('native_view') or value
    return {**value,'protocol_version':native.get('protocol_version', value.get('protocol_version')),
        'rap_devices':native.get('devices',native.get('rap_devices',value.get('rap_devices',[]))),
        'rap_capabilities':native.get('capabilities',native.get('rap_capabilities',value.get('rap_capabilities',[])))}


def source_embodiment(value,binding):
    """Resolve the model normalization profile; hardware opening units stay RAP facts."""
    from .action_public import embodiment_name
    binding = binding or {}
    declared = binding.get('model_embodiment')
    desktop = binding.get('model_family') == DESKTOP
    if value and value in binding.get('compatible_embodiments', ()):
        return value
    if declared == ROBODOJO_ARX5:
        if value in (None, '', 'auto', 'quanta_x1_pro', 'quanta_x1_pro/gripper-g', ROBODOJO_ARX5):
            return ROBODOJO_ARX5
        raise ValueError('当前 RoboDojo 双 X5 与所选模型本体不一致')
    if value == ROBODOJO_ARX5 and binding:
        raise ValueError('RoboDojo ARX X5 需要两个已声明的 X5 和世界坐标末端')
    if desktop and value in (None, '', 'auto') and not declared:
        raise ValueError(DESKTOP_GRIPPER_ERROR)
    if value == 'auto' and binding.get('requires_model_identity') and not declared:
        raise ValueError('当前 RAP 未声明可识别的模型本体；请核对设备与夹爪后选择模型配置')
    if value == 'auto' or (desktop and value in (None, '')):
        value = declared
    embodiment = embodiment_name(value or 'quanta_x1_pro/gripper-g')
    if binding and embodiment.startswith(DESKTOP + '/') != desktop:
        raise ValueError(DESKTOP_TARGET_ERROR)
    if desktop and declared and declared != embodiment:
        raise ValueError('选择的 TeleTwin Desktop 夹爪型号与 RAP 声明不一致')
    return embodiment


def bind_state(binding,state):
    """Freeze live RAP body/tool references with this prediction, not guessed offsets."""
    result=deepcopy(binding)
    for side,arm in result['arms'].items():
        if _needs_spatial_reference(arm):
            source=state.get(side) or {};ref=source.get('policy_reference') or {}
            spatial=source.get('spatial_reference') or {}
            if spatial:
                if (spatial.get('reference_frame')!=arm['reference_frame'] or not spatial.get('source')
                        or not arm.get('model_body_frame') or spatial.get('body_frame')!=arm['model_body_frame']):
                    raise ValueError(f'{side}: RAP spatial reference does not match its declared model body frame')
                root=_matrix_pose(spatial.get('T_reference_body'))
                tool=_matrix_pose(spatial.get('T_eef_tcp'))
                if arm.get('state_tool') not in EE_TOOLS or arm.get('command_tool') not in EE_TOOLS:
                    raise ValueError(f'{side}: RAP spatial tool reference is missing or unsupported')
                arm['body_reference']={'root_world':root,'eef_to_tcp':tool,
                    'source':spatial['source'],'body_frame':spatial['body_frame'],'episode_id':source.get('episode_id')}
                continue
            if arm.get('model_body_frame') or ref.get('quaternion_order')!='xyzw' or not ref.get('source'):
                raise ValueError(f'{side}: RAP body reference and tool offset are required for a body-frame model')
            root=ref.get('root_world');offset=ref.get('tcp_offset_local_m')
            if (not isinstance(root,(list,tuple)) or len(root)!=7 or not isinstance(offset,(list,tuple)) or len(offset)!=3
                    or any(isinstance(v,bool) or not isinstance(v,(int,float)) or not math.isfinite(v) for v in [*root,*offset])):
                raise ValueError(f'{side}: invalid RAP body/tool reference')
            root=list(root);length=math.sqrt(sum(v*v for v in root[3:]))
            if not .9<=length<=1.1:raise ValueError(f'{side}: invalid RAP body quaternion')
            root[3:]=[v/length for v in root[3:]]
            if arm.get('command_tool')!='grasp_center':raise ValueError(f'{side}: unsupported RAP command tool conversion')
            arm['body_reference']={'root_world':root,'tcp_offset_local_m':list(offset),
                'source':ref['source'],'episode_id':source.get('episode_id')}
        elif arm['reference_frame']!='adapter_robot_base':
            raise ValueError(f'{side}: no declared conversion from RAP observation frame to model body frame')
    references=[arm['body_reference'] for arm in result['arms'].values() if arm.get('body_reference')]
    if len({ref['episode_id'] for ref in references})>1:
        raise ValueError('RAP model observations cross episode boundaries')
    declared=[ref for ref in references if ref.get('body_frame')]
    for ref in declared[1:]:
        first=declared[0]
        if (ref['body_frame']!=first['body_frame'] or math.dist(ref['root_world'][:3],first['root_world'][:3])>1e-6
                or abs(sum(a*b for a,b in zip(ref['root_world'][3:],first['root_world'][3:])))<1-1e-6):
            raise ValueError('RAP arms do not share the declared model body reference')
    return result


def _matrix_pose(value):
    """Validate public RAP rigid matrices without depending on Runtime internals."""
    import numpy as np
    from .rap_control import quaternion
    from .vla import _matrix_to_euler_xyz
    try:
        matrix=np.asarray(value,dtype=float)
    except (TypeError,ValueError) as exc:
        raise ValueError('invalid RAP rigid transform') from exc
    if (matrix.shape!=(4,4) or not np.isfinite(matrix).all()
            or not np.allclose(matrix[3],[0,0,0,1],atol=1e-7,rtol=0)
            or not np.allclose(matrix[:3,:3].T@matrix[:3,:3],np.eye(3),atol=1e-6,rtol=0)
            or not np.isclose(np.linalg.det(matrix[:3,:3]),1,atol=1e-6,rtol=0)):
        raise ValueError('invalid RAP rigid transform')
    return [*matrix[:3,3].tolist(),*quaternion(_matrix_to_euler_xyz(matrix[:3,:3]))]


def _rotate(q,v):
    from .rap_control import multiply,inverse
    return multiply(multiply(q,[*v,0]),inverse(q))[:3]


def resolve(value):
    view=descriptor(value)
    states=role_caps(view,'slave').get(('state','state'),{})
    commands=output_caps(view,'slave')
    result={'runtime_id':value.get('runtime_id') or view.get('runtime_id'),'arms':{}}
    if not result['runtime_id']:raise ValueError('RAP runtime identity is required')
    if view.get('boot_id'):
        result['boot_id'] = view['boot_id']
    desktop_arms = set()
    for side in ('left','right'):
        state,command=states.get(side),commands.get(side)
        if not state or not command:raise ValueError(f'{side}: RAP state and pose action are required')
        s,c=_facts(state),_facts(command)
        frame=s.get('reference_frame')
        state_profile = state['definition'].get('profile') or ''
        action_profile = command['definition'].get('profile') or ''
        if state_profile.startswith('rap://desktop/') or action_profile.startswith('rap://desktop/'):
            # The standard Desktop client pairs the follower end_pose and
            # gripper JointState with the same controllers used by this RAP
            # trajectory. Each arm keeps its own native reference.
            if (view.get('protocol_version') != '3'
                    or state_profile != DESKTOP_STATE_PROFILE
                    or not action_profile.startswith(DESKTOP_TRAJECTORY_PROFILE)
                    or state['instance_id'] != command['instance_id']
                    or (s.get('side'), c.get('side')) != (side, side)
                    or s.get('class') != 'follower' or c.get('class') != 'follower'
                    or c.get('gripper_writable') is not True
                    or c.get('layout') != 'xyz_rpy_gripper'
                    or frame != 'adapter_robot_base' or c.get('reference_frame') != frame
                    or s.get('model_body_frame')
                    or s.get('gripper_unit') != 'rad' or c.get('gripper_unit') != 'rad'):
                raise ValueError(DESKTOP_TARGET_ERROR)
            desktop_arms.add(side)
        if not frame or s.get('position_unit')!='m' or c.get('position_unit')!='m':
            raise ValueError(f'{side}: RAP must declare observation frame and metre units')
        if view.get('protocol_version') == '3' and frame != 'adapter_robot_base':
            fields = (state['definition'].get('output') or {}).get('properties') or {}
            if not s.get('model_body_frame') or 'spatial_reference' not in fields:
                raise ValueError(f'{side}: RAP must declare the model body frame and spatial reference for absolute EE actions')
            if s.get('tool_reference') not in EE_TOOLS or c.get('tool_reference') not in EE_TOOLS:
                raise ValueError(f'{side}: RAP must declare observation and command tool points')
        schema=command.get('definition',{}).get('input',{}).get('properties',{})
        frames=schema.get('cmd_frame',{}).get('enum',[])
        if frame!=c.get('reference_frame') and frame not in frames:
            raise ValueError(f'{side}: pose action does not accept the observation frame {frame}')
        if s.get('pose_format')!='xyz_xyzw' or c.get('angle_unit') not in ('rad',None):
            raise ValueError(f'{side}: unsupported RAP pose/unit declaration')
        bounds=s.get('gripper_range')
        normalized=_normalized_opening(c)
        if _normalized_opening(s):
            state_range=[0,1]
        elif s.get('gripper_semantics')==OPENING and isinstance(bounds,list) and len(bounds)==2 and bounds[0]==0:
            state_range=bounds
        elif normalized and isinstance(s.get('gripper_closed'),(int,float)) and isinstance(s.get('gripper_open'),(int,float)):
            state_range=[s['gripper_closed'],s['gripper_open']]
        else:raise ValueError(f'{side}: RAP gripper opening endpoints/direction are missing')
        if not all(isinstance(x,(int,float)) and not isinstance(x,bool) and math.isfinite(x) for x in state_range) or state_range[1]<=state_range[0]:
            raise ValueError(f'{side}: invalid RAP gripper endpoints')
        if normalized:command_range=[0,1]
        elif c.get('gripper_unit')==s.get('gripper_unit') and s.get('gripper_unit')=='rad':command_range=state_range
        else:raise ValueError(f'{side}: RAP command gripper conversion is not declared')
        if side in desktop_arms:
            limits = c.get('gripper_range')
            if (not isinstance(limits, list) or len(limits) != 2
                    or any(type(x) not in (int, float) or not math.isfinite(x) for x in limits)
                    or limits[0] > state_range[0] or limits[1] <= state_range[0]):
                raise ValueError(f'{side}: Desktop trajectory must declare native gripper limits')
            command_range = [state_range[0], min(state_range[1], limits[1])]
        result['arms'][side]={'state_instance':state['instance_id'],'action_instance':command['instance_id'],
            'state_binding':state.get('binding_digest',''),'action_binding':command.get('binding_digest',''),
            'reference_frame':frame,'cmd_frame':frame if frame in frames else '',
            'command_tool':c.get('tool_reference'),
            'state_tool':s.get('tool_reference'),'model_body_frame':s.get('model_body_frame'),
            'feedback_unit':s.get('gripper_unit') or ('normalized_0_1' if _normalized_opening(s) else None),
            'feedback_range':state_range,'command_range':command_range}
    if all(command.get('capability') == 'move_eef' and _facts(command).get('track_completion') == 'commands_sent'
           for command in (commands['left'], commands['right'])):
        result['serial_track'] = True
        if all('target_reached' in _facts(c).get('track_completions', []) for c in commands.values()):
            result['feedback_paced_track'] = True
    if desktop_arms:
        if desktop_arms != set(result['arms']):
            raise ValueError(DESKTOP_TARGET_ERROR)
        result['model_family'] = DESKTOP
    if view.get('protocol_version') == '3':
        frames = {(arm['reference_frame'], arm['cmd_frame'], arm['model_body_frame'])
                  for arm in result['arms'].values()}
        if len(frames) != 1:
            raise ValueError('RAP arms must share an observation and model body frame')
    arms = {cap['instance_id'] for cap in states.values() if cap}
    tools = [device for device in view.get('rap_devices', [])
             if device.get('type') == 'gripper' and device.get('parent_id') in arms]
    tool_ids = {device['instance_id'] for device in tools}
    facts = [_facts(cap) for cap in (*states.values(), *commands.values()) if cap]
    facts.extend(_facts(cap) for cap in view.get('rap_capabilities', [])
                 if cap['instance_id'] in tool_ids)
    hints = {item['wallx_embodiment'] for item in facts if item.get('wallx_embodiment')}
    arm_devices = [device for device in view.get('rap_devices', []) if device['instance_id'] in arms]
    native = [device.get('semantics', {}).get('wallx_embodiment') for device in arm_devices]
    if any(value is not None for value in native):
        if len(native) != 2 or not isinstance(native[0], str) or native[0] != native[1]:
            raise ValueError('RAP 双臂的 WALL X 原生本体声明不一致')
        hints.add(native[0])
    tool_models = {str((item.get('opening_mapping') or {}).get('tool_type', '')).upper()
                   for item in facts}
    for device in view.get('rap_devices', []):
        semantics = device.get('semantics') or {}
        if device['instance_id'] in arms:
            tool_models.add(str(semantics.get('gripper_model', '')).upper())
        elif device['instance_id'] in tool_ids:
            tool_models.add(str(semantics.get('model', '')).upper())
    family = DESKTOP if desktop_arms else 'quanta_x1_pro'
    hints.update(f'{family}/gripper-{kind.lower()}' for kind in tool_models if kind in ('G', 'H'))
    machine_models = {device.get('semantics', {}).get('model') for device in view.get('rap_devices', [])
                      if device['instance_id'] in arms}
    if result.get('serial_track') and all((cap['definition'].get('profile') or '').startswith('rap://robodojo/')
                                          for cap in (*states.values(), *commands.values()) if cap):
        if (len(arms) != 2 or machine_models != {'x5'}
                or not all(arm['reference_frame'] == 'environment_world' and arm['state_tool'] in EE_TOOLS
                           and arm['feedback_unit'] == 'normalized_0_1' for arm in result['arms'].values())):
            raise ValueError('RoboDojo 需要两个已声明的 X5、世界坐标与归一化开度；请更新仿真 RAP')
        hints.add(ROBODOJO_ARX5)
    hints = {source_embodiment(hint, {}) for hint in hints}
    if len(hints) > 1:
        raise ValueError('RAP declares conflicting WALL X embodiment profiles')
    if hints:
        result['model_embodiment'] = hints.pop()
    elif view.get('protocol_version') == '3':
        result['requires_model_identity'] = True
    profiles = [device.get('semantics', {}).get('wallx_compatible_embodiments') for device in arm_devices]
    if any(profile is not None for profile in profiles):
        if (len(profiles) != 2 or profiles[0] != profiles[1] or not isinstance(profiles[0], list)
                or len(profiles[0]) != 1 or profiles[0][0] not in ('quanta_x1_pro/gripper-g', 'quanta_x1_pro/gripper-h')
                or not result.get('model_embodiment')):
            raise ValueError('RAP 双臂的 WALL X 兼容本体声明缺失或不一致')
        result['compatible_embodiments'] = list(profiles[0])
    if result.get('compatible_embodiments') and not all(
            arm['reference_frame'] == 'environment_world' and arm['model_body_frame'] == 'robot_base'
            and arm['state_tool'] in EE_TOOLS and arm['command_tool'] in EE_TOOLS
            and arm['feedback_unit'] == 'normalized_0_1'
            and arm['feedback_range'] == arm['command_range'] == [0, 1] for arm in result['arms'].values()):
        if any(profile is not None for profile in profiles):
            raise ValueError('RAP 兼容本体缺少机器人基座、工具点或归一化夹爪证据')
        result.pop('compatible_embodiments')
    return result


def _model_origin(arm, ref, embodiment):
    if embodiment == ROBODOJO_ARX5:
        if arm['reference_frame'] != 'environment_world' or not ref.get('eef_to_tcp'):
            raise ValueError('ARX X5 requires a measured world reference and EE/TCP transform')
        return [0, 0, 0, 0, 0, 0, 1]
    return ref['root_world']


def model_state(state,binding,gripper_max, *, embodiment=None):
    output=deepcopy(state)
    for side,arm in binding['arms'].items():
        measured=output[side]
        ref=arm.get('body_reference')
        if _needs_spatial_reference(arm) and not ref:
            raise ValueError(f'{side}: body/tool reference was not bound to the observation')
        if ref:
            from .rap_control import inverse,multiply
            root=_model_origin(arm, ref, embodiment);pose=measured['end_pose'];q=pose[3:]
            length=math.sqrt(sum(v*v for v in q));q=[v/length for v in q]
            if ref.get('eef_to_tcp') and arm.get('state_tool')=='grasp_center':
                tool=ref['eef_to_tcp'];eef_q=multiply(q,inverse(tool[3:]))
                shift=_rotate(eef_q,tool[:3]);pose=[*(pose[i]-shift[i] for i in range(3)),*eef_q];q=eef_q
            measured['end_pose']=[*_rotate(inverse(root[3:]),[a-b for a,b in zip(pose[:3],root[:3])]),
                *multiply(inverse(root[3:]),q)]
        # The common RAP client may already expose normalized feedback.
        bounds=[0,1] if measured.get('gripper_unit')=='normalized_0_1' else arm['feedback_range']
        value=measured['gripper']
        if isinstance(value,bool) or not isinstance(value,(int,float)) or not math.isfinite(value):raise ValueError('nonfinite gripper feedback')
        if binding.get('model_family') == DESKTOP:
            # Preserve the native radians observed by the direct client. If a
            # shared caller normalized the feedback, recover its native units.
            if measured.get('gripper_unit') == 'normalized_0_1':
                closed, opened = arm['feedback_range']
                value = closed + value * (opened - closed)
            measured['gripper'] = value
        else:
            measured['gripper']=(value-bounds[0])/(bounds[1]-bounds[0])*gripper_max
        measured['gripper_unit']='normalized_0_1' if embodiment == ROBODOJO_ARX5 else 'rad'
        measured['gripper_range']=[0,gripper_max]
    return output


def robot_actions(actions, binding, gripper_max, *, anchor_index=None, embodiment=None):
    output=[list(row) for row in actions]
    for index,side in enumerate(('left','right')):
        arm = binding['arms'][side]
        closed,opened=arm['command_range']
        for row_index, row in enumerate(output):
            ref=arm.get('body_reference')
            if _needs_spatial_reference(arm) and not ref:
                raise ValueError(f'{side}: body/tool reference was not bound to the prediction')
            if ref:
                from .rap_control import multiply,quaternion,rpy
                base=index*7;root=_model_origin(arm, ref, embodiment);q=multiply(root[3:],quaternion(row[base+3:base+6]))
                position=_rotate(root[3:],row[base:base+3])
                if arm['command_tool'] == 'grasp_center':
                    tool=ref.get('eef_to_tcp') or [*ref['tcp_offset_local_m'],0,0,0,1]
                    position=[a+b for a,b in zip(position,_rotate(q,tool[:3]))]
                    q=multiply(q,tool[3:])
                row[base:base+6]=[*(a+b for a,b in zip(root[:3],position)),*rpy(q)]
            raw=row[index*7+6]
            if isinstance(raw,bool) or not isinstance(raw,(int,float)) or not math.isfinite(raw):
                raise ValueError('model gripper target violates its source contract')
            if row_index == anchor_index:
                # A measured RTC origin can overshoot a calibrated end stop.
                # Project only its copy for the command grid into the RAP range.
                raw = min(gripper_max, max(0, raw))
            elif not 0 <= raw <= gripper_max:
                raise ValueError('model gripper target violates its source contract')
            if binding.get('model_family') == DESKTOP:
                row[index*7+6] = min(opened, max(closed, raw))
            else:
                row[index*7+6]=closed+raw/gripper_max*(opened-closed)
    return output
