"""One declaration matrix for model selection and admission; no model/robot I/O."""
import copy
import json
import pytest
from data_sources.vla_negotiation import evaluate, machine_inventory
from rap_discovery import supports_vla


def descriptor(reset_reference=True, arms=2):
    devices, caps = [], []
    for i, side in enumerate(('left','right')[:arms]):
        ident = f'unit{i+17}'  # No model/vendor or legacy arm-name matching.
        devices.append(dict(instance_id=ident,type='arm',semantics=dict(side=side,joint_count=6)))
        caps.append(dict(instance_id=ident,capability='state',definition=dict(kind='state',semantics=dict(side=side))))
        caps.append(dict(instance_id=ident,capability='follow_trajectory',definition=dict(kind='action',
            input=dict(properties=dict(control_dt_s=dict(minimum=.005),interpolation=dict(maximum=20),
                                       cmd_frame=dict(enum=['environment_world','init_ee_pose']))),
            semantics=dict(layout='xyz_rpy_gripper',pose_format='xyz_rpy',reference_frame='environment_world',
                gripper_normalization='official normalized gripper target: 0 closed, 1 open; the official action manager maps it to its raw joint range',
                gripper_closed=0,gripper_open=4.5,policy_init_ee_pose_supported=reset_reference))))
    return dict(rpc_service='rap.v3.RAP',motion_contract='rap://motion/dual-arm-ee-trajectory/v1',
                rap_devices=devices,rap_capabilities=caps,native_view=dict(devices=devices,capabilities=caps),
                cameras=[dict(id='camera_'+slot) for slot in ('front','left','right')])


def model():
    return dict(id='any-checkpoint',label='Declared checkpoint',transport='harrix-msgpack',
        api_key='not-public',uri='ws://private-service',
        profile=dict(pose_reference='init_ee_pose',gripper_convention='native',
            gripper_calibration=dict(encoding='linear_opening',direction='positive_opens',
                arms=[dict(closed=0,open=4),dict(closed=0,open=4)])))


def test_explicit_frame_and_calibration_produce_an_executable_conversion_plan():
    report = evaluate(descriptor(),model())
    assert report['compatible'] and report['status']=='converted'
    assert {r['code'] for r in report['conversions']} == {'quaternion_to_euler_xyz','declared_reset_frame','calibrated_gripper_range'}
    assert report['model']['output']['dimensions']==14
    assert len(report['machine']['arms'])==2
    assert 'not-public' not in json.dumps(report) and 'private-service' not in json.dumps(report)
    assert supports_vla(descriptor(),model()) == report['compatible']


def test_r5_reset_reference_failure_is_distinct_from_undeclared_checkpoint_units():
    report = evaluate(descriptor(False),model())
    assert not report['compatible']
    assert report['reasons'][0]['code']=='reset_reference_missing'
    assert '当前位姿冒充' in report['summary']
    report = evaluate(descriptor(False),{'id':'legacy-model'})
    assert report['reasons'][0]['code']=='model_units_undeclared'


@pytest.mark.parametrize('mutation,code', [
    ('camera','camera_views_missing'),('frame','command_frame_unsupported'),
    ('schema','trajectory_contract_incomplete'),('transport','transport_adapter_unavailable'),
    ('profile','model_profile_invalid')])
def test_each_failed_condition_is_reported_and_blocks_selection(mutation,code):
    device, option = descriptor(),model()
    if mutation=='camera':device['cameras'].pop()
    if mutation=='frame':device['rap_capabilities'][1]['definition']['input']['properties']['cmd_frame']['enum']=['environment_world']
    if mutation=='schema':device['rap_capabilities'][1]['definition']['input']['properties'].pop('control_dt_s')
    if mutation=='transport':option['transport']='unsupported-wire'
    if mutation=='profile':option['profile']['state']={'format':'invented'}
    report=evaluate(device,option)
    assert not report['compatible'] and not supports_vla(device,option)
    assert code in {r['code'] for r in report['reasons']}


def test_joint_robot_does_not_receive_cartesian_rows_without_a_kinematic_binding():
    device=descriptor()
    device['motion_contract']='rap://robodojo/move-joints/v2'
    report=evaluate(device,model())
    assert not report['compatible']
    assert 'joint_policy_required' in {r['code'] for r in report['reasons']}
    assert '逆运动学' in report['summary']


def test_single_arm_does_not_become_dual_arm_by_shape_padding():
    device=descriptor(arms=1);device.pop('motion_contract')
    report=evaluate(device,model())
    assert not report['compatible']
    assert 'arm_count_mismatch' in {r['code'] for r in report['reasons']}


def test_all_declared_driving_modes_are_visible_even_when_not_model_compatible():
    device=descriptor(False)
    for name,fields in [('move_eef',{'target_pose':{}}),('move_joints',{'joint_positions':{}})]:
        device['rap_capabilities'].append(dict(instance_id='unit17',capability=name,
            definition=dict(kind='action',input=dict(properties=fields))))
    assert {m['capability'] for m in machine_inventory(device)['drive_modes']} == {'follow_trajectory','move_eef','move_joints'}


def test_platform_feature_flags_are_not_a_native_capability_array():
    assert machine_inventory({'capabilities':{'joint_zero_available':True}})['drive_modes']==[]


def observation_model():
    from cerebellum_robot.vla_profile import declared_action_profile

    profile = model()["profile"]
    return {
        "id": "any-observation-service",
        "declared_action_profile": declared_action_profile({"action_contract": {
            **profile, "schema": "wallx.action-contract/v2",
            "layout": "dual_arm_xyz_rpy_gripper", "position_unit": "m", "angle_unit": "rad",
            "pose_reference": "observation", "observation_references": ["init_ee_pose", "native"],
            "native_gripper_unit": "rad",
        }}),
    }


def native_observation_device(frame):
    device = descriptor(False)
    for cap in device["rap_capabilities"]:
        definition = cap["definition"]
        semantics = definition["semantics"]
        if cap["capability"] == "state":
            semantics.update(reference_frame=frame, pose_format="xyz_xyzw", position_unit="m",
                             gripper_unit="rad", gripper_range=[0, 4],
                             gripper_semantics="opening; 0=closed, maximum=open")
        else:
            definition["input"]["properties"].pop("cmd_frame")
            for key in ("gripper_normalization", "gripper_closed", "gripper_open"):
                semantics.pop(key)
            semantics.update(reference_frame=frame, position_unit="m", angle_unit="rad",
                             gripper_unit="rad", gripper_range=[-.1, 4])
    return device


def test_same_observation_model_resolves_to_each_devices_declared_route():
    from data_sources.vla_negotiation import negotiate

    option = observation_model()
    original = copy.deepcopy(option)
    native, report = negotiate(native_observation_device("arbitrary_arm_base"), option)
    assert native["profile"]["pose_reference"] == "native"
    assert report["compatible"]
    assert report["conversions"][-1]["frames"] == dict.fromkeys(("left", "right"), "arbitrary_arm_base")
    reset, reset_report = negotiate(descriptor(), option)
    assert reset["profile"]["pose_reference"] == "init_ee_pose"
    assert reset["action_contract_digest"] == native["action_contract_digest"]
    assert reset_report["compatible"] and option == original
    assert not evaluate(native_observation_device("arbitrary_arm_base"), model())["compatible"]


def test_serial_pose_without_model_binding_reports_one_device_specific_reason(monkeypatch):
    from data_sources import vla_negotiation

    device = descriptor(False)
    device.update(motion_contract=vla_negotiation.SERIAL_POSE_CONTRACT, label='serial-sim')
    monkeypatch.setattr(vla_negotiation, 'serial_pose_adapter', lambda descriptor: {'targets': []})
    report = evaluate(device, observation_model())
    assert not report['compatible']
    assert [reason['code'] for reason in report['reasons']] == ['serial_pose_model_binding_missing']
    assert len(report['attempted_observation_references']) == 2
    assert report['summary'].count('serial-sim') == 1
    assert '坐标系与工具点绑定' in report['summary']


@pytest.mark.parametrize("change", ["frame", "tool", "required_frame", "gripper", "unit"])
def test_missing_native_binding_cannot_be_inferred_from_matching_layout(change):
    from data_sources.vla_negotiation import negotiate

    device = native_observation_device("generic_base")
    command = device["rap_capabilities"][-1]["definition"]
    if change == "frame":
        command["semantics"]["reference_frame"] = "map"
    elif change == "tool":
        command["semantics"]["feedback_pose_field"] = "tcp_pose"
    elif change == "required_frame":
        command["input"]["required"] = ["cmd_frame"]
    elif change == "gripper":
        command["semantics"]["gripper_range"] = [0, 1]
    else:
        command["semantics"]["angle_unit"] = "deg"
    effective, report = negotiate(device, observation_model())
    assert effective is None
    assert report["reasons"][0]["code"] == "native_observation_binding_missing"
    assert [a["pose_reference"] for a in report["attempted_observation_references"]] == [
        "init_ee_pose", "native"]
