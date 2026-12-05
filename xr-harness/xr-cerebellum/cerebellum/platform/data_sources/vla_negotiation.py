"""Declaration-only model/robot negotiation; the executable adapters are finite.

Transport, state/action representation, frames and units are separate contracts.
This module never probes a model, fetches a robot or acquires motion control.
"""
from collections.abc import Mapping
import math

from cerebellum_robot.motion_bridge import SERIAL_POSE_CONTRACT, serial_pose_adapter
from cerebellum_robot.rap_arm_mapping import command_pose_field, role_caps
from cerebellum_robot.vla_profile import action_contract_digest, observation_references, resolve_profile
from .model_contract import model_contract_error


def machine_inventory(descriptor):
    descriptor = descriptor or {}
    native = descriptor.get('native_view') or descriptor
    devices = native.get('devices')
    if not isinstance(devices,(list,tuple)):
        devices=native.get('rap_devices') or descriptor.get('rap_devices') or []
    caps = native.get('capabilities')
    if not isinstance(caps,(list,tuple)):
        caps=native.get('rap_capabilities') or descriptor.get('rap_capabilities') or []
    devices = {d['instance_id']: d for d in devices if isinstance(d, Mapping)}
    arms = []
    for ident, device in devices.items():
        if device.get('type') != 'arm': continue
        facts = device.get('semantics') or {}
        arms.append(dict(instance_id=ident, side=facts.get('side'),
                         joint_count=facts.get('joint_count'), tool_reference=facts.get('tool_reference')))
    modes = []
    for cap in caps:
        if not isinstance(cap,Mapping): continue
        definition = cap.get('definition') or {}
        if definition.get('kind') != 'action': continue
        if cap.get('capability') not in ('follow_trajectory', 'move_eef', 'move_joints', 'joint_command', 'joint_velocity', 'joint_effort'):
            continue
        semantics = {**(definition.get('semantics') or {}), **(cap.get('parameters') or {})}
        fields = (definition.get('input') or {}).get('properties') or {}
        modes.append(dict(instance_id=cap.get('instance_id'), capability=cap.get('capability'),
                          profile=definition.get('profile'), input_fields=sorted(fields),
                          layout=semantics.get('layout'), pose_format=semantics.get('pose_format'),
                          reference_frame=semantics.get('reference_frame'),
                          command_frames=(fields.get('cmd_frame') or {}).get('enum', []),
                          position_unit=semantics.get('position_unit'), angle_unit=semantics.get('angle_unit'),
                          joint_names=semantics.get('joint_names'),
                          reset_reference=semantics.get('policy_init_ee_pose_supported'),
                          rtc=semantics.get('rtc', False)))
    return dict(arms=arms, drive_modes=modes,
                cameras=[dict(id=c.get('id'), role=c.get('role')) for c in descriptor.get('cameras', [])])


def trajectory_contract_error(descriptor):
    """The existing native trajectory writer's structural preconditions."""
    source = descriptor.get('rap_capabilities')
    if not isinstance(source, (list, tuple)): source = descriptor.get('capabilities')
    if not isinstance(source, (list, tuple)): source = ()
    caps = [c for c in source or [] if c.get('capability') == 'follow_trajectory'
            and (c.get('definition') or {}).get('kind') == 'action']
    if len({c.get('instance_id') for c in caps if c.get('instance_id')}) < 2:
        return ('native profile 未声明双臂 follow_trajectory 动作；'
                'move_eef 不会被别名成 VLA 契约（未预留资源、未发车）')
    for cap in caps:
        definition = cap.get('definition') or {}
        semantics = definition.get('semantics') or {}
        properties = (definition.get('input') or {}).get('properties') or {}
        key = f"{cap.get('instance_id')}.follow_trajectory"
        if semantics.get('layout') != 'xyz_rpy_gripper':
            return f'{key} 需要 semantics.layout=xyz_rpy_gripper'
        if not isinstance((properties.get('control_dt_s') or {}).get('minimum'), (int, float)):
            return f'{key} 缺 control_dt_s.minimum 输入模式'
        if not isinstance((properties.get('interpolation') or {}).get('maximum'), (int, float)):
            return f'{key} 缺 interpolation.maximum 输入模式'
    return ''


def _model_reason(message):
    if 'reset reference' in message:
        return 'reset_reference_missing', '模型需要 init_ee_pose 初始末端参考；设备未声明同次采集的复位参考，不能用当前位姿冒充。'
    if 'explicit model gripper/frame' in message:
        return 'model_units_undeclared', '模型未明确声明坐标参考与夹爪开闭范围；设备使用归一化夹爪命令，不能猜测模型输出的单位。'
    if 'model frame' in message:
        return 'command_frame_unsupported', '设备未声明模型要求的命令坐标系，也没有已验证的坐标转换依据。'
    if 'two declared arm' in message:
        return 'arm_count_mismatch', '模型输出双臂动作；设备没有声明可执行的双臂轨迹能力。'
    if 'gripper' in message:
        return 'gripper_contract_missing', '夹爪输入/反馈范围或模型标定不完整，无法执行有依据的双向范围转换。'
    return 'model_contract_invalid', message


def _evaluate(descriptor, option):
    """Return the same decision and executable conversion plan used at admission."""
    descriptor = descriptor or {}
    report = dict(backend_id=option.get('id', ''), label=option.get('label') or option.get('id', ''),
                  compatible=False, status='unsupported', verification='declaration_only',
                  reasons=[], conversions=[], model={}, machine=machine_inventory(descriptor))
    def reject(code, message, **facts):
        existing = next((r for r in report['reasons'] if r['code']==code),None)
        if existing is not None:
            existing.update(message=message,**facts)
            return
        report['reasons'].append(dict(code=code, message=message, **facts))
    try:
        profile = resolve_profile({key: option[key] for key in ('preset', 'profile') if key in option})
    except ValueError as exc:
        reject('model_profile_invalid', str(exc))
        report['summary'] = str(exc)
        return report
    sources = {v['source'] for v in profile['views']}
    first = profile['task_first_frame']
    if first['enabled']:
        sources.discard('task_first_frame'); sources.add(first['source'])
    report['model'] = dict(input=dict(state=profile['state'], views=sorted(sources),
                                      pose_reference=profile['pose_reference'],
                                      gripper_convention=profile['gripper_convention']),
                           output=dict(layout=profile['response']['layout'], arms=2, dimensions=14,
                                       pose_reference=profile['pose_reference'], space='end_effector_pose'))
    contract = descriptor.get('motion_contract')
    transport = option.get('transport', 'harrix-msgpack')
    serial_pose = contract == SERIAL_POSE_CONTRACT
    message = "" if serial_pose or transport == "wallx-public-v2" else model_contract_error(descriptor, option)
    if message:
        code, text = _model_reason(message)
        reject(code, text, detail=message)
    if transport == 'openpi-joint14':
        sources = {'camera_front','camera_left','camera_right'}
        report['model']['input'].update(views=sorted(sources),state=dict(format='dual_joint6_gripper',joint_unit='rad'))
        report['model']['output'].update(space='joint_position',layout='dual_joint6_gripper')
    joint = contract == 'rap://robodojo/move-joints/v2'
    eef = contract in ('rap://motion/dual-arm-ee-trajectory/v1', 'rap://robodojo/move-eef/v2', SERIAL_POSE_CONTRACT)
    if serial_pose:
        if not serial_pose_adapter(descriptor):
            reject('serial_pose_contract_incomplete','逐目标位姿驱动缺少明确的输入、单位、参考系或完成语义。')
        report['conversions'].append(dict(code='serial_pose_writer',description='逐行发送真实 move_eef；保留原生控制间隔和 commands_sent 语义，不提供 dense RTC 或到位保证。'))
        if transport!='wallx-public-v2':
            device = descriptor.get('label') or descriptor.get('runtime_id')
            target = f'执行端「{device}」' if device else '当前执行端'
            reject('serial_pose_model_binding_missing',
                   f'{target}使用逐目标位姿控制，此模型连接缺少相匹配的坐标系与工具点绑定。')
    if transport == 'wallx-public-v2':
        from cerebellum_robot.action_binding import resolve, source_embodiment
        report['model']['input']['pose_reference']='embodiment_body'
        report['model']['output'].update(pose_reference='embodiment_body')
        report['model']['input'].update(embodiment=option.get('embodiment', 'quanta_x1_pro/gripper-g'))
        try:
            binding=resolve(descriptor)
            from cerebellum_robot.action_public import ROBODOJO_ARX5
            embodiment = source_embodiment(option.get('embodiment'), binding)
            report['model']['input']['embodiment'] = embodiment
            if binding.get('compatible_embodiments'):
                report['model']['input']['compatible_embodiments'] = binding['compatible_embodiments']
            if embodiment == ROBODOJO_ARX5:
                report['model']['input']['pose_reference'] = 'environment_world'
                report['model']['output']['pose_reference'] = 'environment_world'
            report['conversions'].append(dict(code='rap_body_tool_binding',description='按 RAP 本体参考、EE/TCP 工具点与开闭端点转换；世界坐标设备还需同次 Read 的参考及 episode，执行前复验。',binding=binding))
        except ValueError as exc:
            reject('model_observation_binding_missing',str(exc))
    if joint:
        if transport != 'openpi-joint14' or option.get('model_control_hz', 25) != 25:
            reject('joint_policy_required', '设备执行双臂关节目标，当前模型输出末端动作；需要匹配的关节模型，或已绑定运动学模型的逆运动学转换。',
                   required='openpi-joint14 at 25 Hz', available=transport)
    elif eef:
        if transport not in ('harrix-msgpack', 'wallx-public-v2'):
            reject('transport_adapter_unavailable', '当前末端执行路径尚未接入该模型传输适配器。', required='harrix-msgpack', available=transport)
    else:
        arms = report['machine']['arms']
        if len(arms) == 1:
            reject('arm_count_mismatch', '当前模型输出双臂 14 维动作，设备只有一条机械臂；平台不会丢弃另一臂动作或复制一条臂。', required=2, available=1)
        else:
            reject('execution_route_unavailable', '设备的动作能力尚不能组成当前模型的双臂执行路径；请查看已声明的驱动方式及缺失条件。', available=contract)
    missing = sorted(sources - {c.get('id') for c in descriptor.get('cameras', [])})
    if missing:
        reject('camera_views_missing', '缺少模型要求的相机视角：'+'、'.join(missing), missing=missing)
    if descriptor.get('rpc_service') == 'rap.v3.RAP' and contract == 'rap://motion/dual-arm-ee-trajectory/v1':
        message = trajectory_contract_error(descriptor)
        if message: reject('trajectory_contract_incomplete', message)
    if not report['reasons']:
        if not joint and profile['state']['pose'] == 'euler_xyz':
            report['conversions'].append(dict(code='quaternion_to_euler_xyz', description='读取的 XYZW 四元数转换为模型的 XYZ 欧拉角，保留米/弧度单位。'))
        if profile['pose_reference'] == 'init_ee_pose':
            report['conversions'].append(dict(code='declared_reset_frame', description='使用同次采集的 SDK 初始末端参考，双向转换模型偏移与执行坐标。'))
        if profile['gripper_convention'] == 'native':
            report['conversions'].append(dict(code='calibrated_gripper_range', description='按模型声明的开闭端点与设备归一化契约双向转换夹爪值。'))
        report.update(compatible=True, status='converted' if report['conversions'] else 'direct',
                      summary='可通过标准转换执行' if report['conversions'] else '可直接执行')
    else:
        report['summary'] = '；'.join(r['message'] for r in report['reasons'])
    return report


def _semantics(capability):
    return {**((capability.get("definition") or {}).get("semantics") or {}),
            **(capability.get("parameters") or {})}


def _bounds(value):
    return (isinstance(value, (list, tuple)) and len(value) == 2
            and all(type(item) in (int, float) and math.isfinite(item) for item in value)
            and value[0] < value[1])


def _native_observation_frames(descriptor, declaration):
    """Find a lossless default Read-to-Write binding for both addressed arms."""
    view = descriptor.get("native_view") or descriptor
    groups = role_caps({
        "protocol_version": view.get("protocol_version") or "3",
        "rap_devices": view.get("devices") or descriptor.get("rap_devices") or [],
        "rap_capabilities": view.get("capabilities") or descriptor.get("rap_capabilities") or [],
    }, "slave")
    states = groups.get(("state", "state"), {})
    actions = groups.get(("action", "follow_trajectory"), {})
    frames = {}
    for index, side in enumerate(("left", "right")):
        state, action = states.get(side), actions.get(side)
        if not state or not action:
            raise ValueError(f"{side}: missing an unambiguous state and follow_trajectory pair")
        feedback, command = _semantics(state), _semantics(action)
        reference = feedback.get("reference_frame")
        if (not isinstance(reference, str) or not reference
                or reference != command.get("reference_frame")
                or command_pose_field(state, action) != "end_pose"
                or feedback.get("pose_format") != "xyz_xyzw"
                or command.get("layout") != "xyz_rpy_gripper"
                or feedback.get("position_unit") != "m" or command.get("position_unit") != "m"
                or command.get("angle_unit") != "rad"):
            raise ValueError(f"{side}: state and default trajectory must declare the same frame and tool")
        schema = action["definition"].get("input") or {}
        frame_field = (schema.get("properties") or {}).get("cmd_frame")
        if ("cmd_frame" in (schema.get("required") or [])
                or (frame_field and frame_field.get("default") != reference)):
            raise ValueError(f"{side}: default trajectory frame is not explicit")
        expected = declaration["gripper_calibration"]["arms"][index]
        opening = [expected["closed"], expected["open"]]
        target = command.get("gripper_range")
        unit = declaration["native_gripper_unit"]
        if (feedback.get("gripper_unit") != unit or command.get("gripper_unit") != unit
                or feedback.get("gripper_semantics") != "opening; 0=closed, maximum=open"
                or feedback.get("gripper_range") != opening or not _bounds(target)
                or target[0] > opening[0] or target[1] < opening[1]):
            raise ValueError(f"{side}: native gripper opening unit, direction or endpoints do not match")
        frames[side] = reference
    return frames


def negotiate(descriptor, option):
    """Return the effective option and decision together, with no device I/O."""
    references = observation_references(option)
    if not references:
        return option, _evaluate(descriptor, option)
    descriptor = descriptor or {}
    declaration = option["declared_action_profile"]
    attempts = []
    for reference in references:
        gripper = reference == "init_ee_pose"
        effective = {
            **option,
            "profile": {**(option.get("profile") or {}), "pose_reference": reference,
                        "gripper_convention": declaration["gripper_convention"] if gripper else None,
                        "gripper_calibration": declaration.get("gripper_calibration") if gripper else None},
            "action_contract_digest": action_contract_digest(declaration),
        }
        report = _evaluate(descriptor, effective)
        if report["compatible"] and reference == "native":
            try:
                frames = _native_observation_frames(descriptor, declaration)
            except ValueError as exc:
                message = f"RAP 原生参考系、工具点或夹爪声明不匹配：{exc}"
                report.update(compatible=False, status="unsupported", summary=message,
                              reasons=[dict(code="native_observation_binding_missing", message=message)],
                              conversions=[])
            else:
                report["conversions"].append(dict(
                    code="native_observation_frame", frames=frames,
                    description="模型在观测参考系返回绝对目标；按双臂 RAP 声明绑定同参考系轨迹。"))
                report.update(status="converted", summary="可通过标准转换执行")
        if report["compatible"]:
            return effective, report
        attempts.append(dict(pose_reference=reference, reasons=report["reasons"]))
    report["attempted_observation_references"] = attempts
    if any(attempt["reasons"] != report["reasons"] for attempt in attempts):
        report["summary"] = "；".join(
            f"{attempt['pose_reference']}：" + "；".join(r["message"] for r in attempt["reasons"])
            for attempt in attempts)
    return None, report


def evaluate(descriptor, option):
    """Public compatibility projection of the shared execution decision."""
    return negotiate(descriptor, option)[1]


def matrix(descriptor, options):
    return [evaluate(descriptor, option) for option in options]
