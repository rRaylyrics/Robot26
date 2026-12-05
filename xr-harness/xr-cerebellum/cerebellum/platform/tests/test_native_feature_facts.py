"""Native feature facts must not be replaced by legacy bimanual assumptions."""
import copy
from unittest.mock import patch

import pytest
from google.protobuf.json_format import ParseDict
from cerebellum_robot.rap_protocol import rap_pb2 as pb
from cerebellum_robot.rap_v3_protocol import rap_pb2 as v3
import rap_discovery

from cerebellum.platform import system0_features, system0_devices, system0_requirements


def native(dual=False):
    devices, caps = [], []
    for index, side in enumerate(('left', 'right') if dual else ('left',), 1):
        arm, grip = f'arm{index}', f'gripper{index}'
        devices.extend([
            dict(instance_id=arm, type='arm', semantics={'side':side}),
            dict(instance_id=grip, type='gripper', parent_id=arm)])
        for instance, name, kind in [(arm,'state','state'),
                                     (arm,'follow_trajectory','action'),
                                     (arm,'return_home','action'),
                                     (grip,'set_gripper_position','action')]:
            caps.append(dict(instance_id=instance, capability=name, definition=dict(
                kind=kind, profile=f'rap://native/{name}/v3',
                output={'properties':{'end_pose':{},'joints_pos':{}}} if kind=='state' else {})))
    devices.append(dict(instance_id='environment',type='environment'))
    caps.append(dict(instance_id='environment',capability='reset',definition=dict(kind='action')))
    return dict(id='native',runtime_id='native',rpc_service='rap.v3.RAP',
                rap_devices=devices,rap_capabilities=caps)


def features(descriptor):
    return {f['id']:f for f in system0_features.report({},descriptor)['features']}


def test_native_single_arm_has_state_action_gripper_home_and_env():
    found = features(native())
    for name in ('state','run','pose_map','gripper','home','env'):
        assert found[name]['available'], (name, found[name])
    assert not found['joint_map']['available']


def test_read_only_facts_do_not_invent_actions_or_home():
    descriptor = native()
    descriptor['rap_capabilities'] = [c for c in descriptor['rap_capabilities']
                                       if c['definition']['kind']=='state']
    found = features(descriptor)
    assert found['state']['available']
    assert all(not found[k]['available'] for k in ('run','gripper','home','env'))


def test_native_home_needs_coverage_for_every_declared_motion_arm():
    descriptor = native(dual=True)
    descriptor['interfaces']=['ReturnHome']
    assert features(descriptor)['home']['available']
    descriptor['rap_capabilities'] = [c for c in descriptor['rap_capabilities']
        if (c['instance_id'],c['capability']) != ('arm2','return_home')]
    assert not features(descriptor)['home']['available']


def test_native_joint_state_and_action_do_not_require_side_or_tcp_projection():
    descriptor=dict(rpc_service='rap.v3.RAP',rap_devices=[dict(instance_id='arm1',type='arm')],
        rap_capabilities=[
            dict(instance_id='arm1',capability='state',definition=dict(kind='state',access='read',
                profile='rap://test/joint-state/v1',output={'properties':{'positions':{'type':'object'}}})),
            dict(instance_id='arm1',capability='move_joints',definition=dict(kind='action',access='write',
                profile='rap://test/joint-move/v1',input={'properties':{'targets':{'type':'object'}}}))])
    found=features(descriptor)
    assert found['run']['available'] and found['joint_map']['available']
    assert not found['pose_map']['available'] and not found['home']['available']
    descriptor['rap_capabilities'][1]['definition']['access']='read'
    found=features(descriptor)
    assert not found['run']['available'] and not found['joint_map']['available']
    descriptor['rap_capabilities'][1]['definition']['access']='write'
    descriptor['rap_capabilities'][1]['instance_id']='arm2'
    assert not features(descriptor)['run']['available']


def test_two_native_joint_actions_do_not_invent_a_home_or_precision():
    descriptor=native(dual=True)
    descriptor['rap_capabilities']=[c for c in descriptor['rap_capabilities']
        if c['capability'] in ('state','follow_trajectory')]
    for c in descriptor['rap_capabilities']:
        if c['capability']=='follow_trajectory':c['capability']='move_joints'
    assert features(descriptor)['joint_map']['available']
    assert not features(descriptor)['home']['available']


@pytest.mark.parametrize('access,available',[('write',True),('read',False),('',False)])
def test_environment_reset_uses_the_native_management_service_access(access,available):
    descriptor = native()
    cap = next(c for c in descriptor['rap_capabilities'] if c['capability']=='reset')
    cap['definition'].update(kind='service',access=access)
    assert features(descriptor)['env']['available']==available


def test_inventory_gripper_agrees_with_native_feature_fact():
    descriptor = native()
    profile = dict(id='native',label='Native',descriptor=descriptor)
    machine = system0_devices.machines_payload(
        {'native':profile},{'native':dict(id='native',motion_addr='host:1')})[0]
    assert machine['gripper']
    assert next(f for f in machine['features'] if f['id']=='gripper')['available']


def test_input_modes_read_device_side_without_reintroducing_hardware_roles():
    modes = system0_requirements.input_modes(native(dual=True))
    assert modes['pose_source'] and modes['joint_source']
    assert modes['source_roles']==[]
    assert not modes['handles']


def _native_pair():
    from cerebellum.platform.tests.test_system0_requirements import neutral_descriptor

    source = neutral_descriptor()
    states = {c['instance_id']: c for c in source['rap_capabilities']
              if c['capability'] == 'state'}
    for device in source['rap_devices']:
        if device['type'] == 'arm':
            side = states[device['instance_id']]['definition']['semantics'].pop('side')
            device['semantics'] = {'side': side}
    return source


@pytest.mark.parametrize('mutation,expected', [
    ('none',True),('single',False),('wrong_unit',False),('duplicate_views',False)])
def test_dual_vla_projection_requires_a_valid_pair_and_canonical_views(mutation,expected):
    source = _native_pair()
    if mutation=='single':
        source['rap_capabilities'] = [c for c in source['rap_capabilities']
                                      if not c['instance_id'].startswith('arm2')]
        source['rap_devices'] = [d for d in source['rap_devices']
                                if not d['instance_id'].startswith('arm2')]
    if mutation=='wrong_unit':
        for cap in source['rap_capabilities']:
            if cap['capability']=='state':
                cap['definition']['semantics']['position_unit']='mm'
    description = v3.Description(protocol_version='3',runtime_id='fixture')
    for cap in source['rap_capabilities']:
        ParseDict(cap,description.capabilities.add())
    for device in source['rap_devices']:
        ParseDict(device,description.devices.add())
    description.capabilities.add(instance_id='camera.front',capability='rgb',
                                  definition=v3.CapabilityDefinition(kind='observation'))
    views = (['camera_front']*3 if mutation=='duplicate_views'
             else ['camera_front','camera_left','camera_right'])
    with patch.object(rap_discovery,'normalize_cameras',return_value=[{'id':v} for v in views]):
        result = rap_discovery.native_description({'id':'fixture','motion_addr':'host:1'},description)
    assert ('motion_contract' in result)==expected


def test_single_native_arm_is_selectable_without_bimanual_model_projection():
    source = _native_pair()
    source['rpc_service']='rap.v3.RAP'
    source['rap_capabilities']=[c for c in source['rap_capabilities']
                                if not c['instance_id'].startswith('arm2')]
    source['rap_devices']=[d for d in source['rap_devices']
                           if not d['instance_id'].startswith('arm2')]
    original = copy.deepcopy(source)
    profile = dict(id='single',label='Single',kind='input',descriptor=source,
                   connection=dict(configured=True,motion_addr='host:1'))
    assert not system0_requirements.match(source,'slave')['ok']  # bimanual teleop path
    assert system0_devices.execution_supported(profile)
    assert system0_devices.device_option(profile,'slave')['available']
    assert system0_devices.merge_selection({}, {'single':profile},
        slave={'system0':'single'})['slave']['system0']=='single'
    assert source==original and 'motion_contract' not in source
    source['rap_capabilities']=[c for c in source['rap_capabilities']
                               if c['definition']['kind']!='action']
    assert not system0_devices.execution_supported(profile)


def test_ambiguous_native_arm_is_not_silently_dropped_from_selection():
    source = _native_pair()
    source['rpc_service']='rap.v3.RAP'
    source['rap_devices'].append(dict(instance_id='spare',type='arm',semantics=dict(side='left')))
    spare = copy.deepcopy(source['rap_capabilities'][0])
    spare['instance_id']='spare'
    source['rap_capabilities'].append(spare)
    assert system0_devices.native_arm_execution_match(source) is None


def test_native_camera_metadata_and_direct_streams_survive_legacy_projection():
    from cerebellum_robot.rap_v3_protocol import rap_pb2 as v3
    raw = v3.Description(protocol_version='3',runtime_id='native-cameras')
    raw.devices.add(instance_id='arm1',type='arm',semantics={'side':'left'})
    for ident,role,mount,side,parent in [
        ('camera.front','external_left','external','left','robot'),
        ('camera.wrist1','wrist','wrist','','arm1'),
        ('camera.exterior1','external_right','external','right','robot')]:
        raw.devices.add(instance_id=ident,type='camera',parent_id=parent,
            semantics={'role':role,'mount':mount,**({'side':side} if side else {})})
        cap=raw.capabilities.add(instance_id=ident,capability='rgb',definition=v3.CapabilityDefinition(
            kind='observation',profile='rap://vision/rgb-image/v1',summary='old legacy wrist label'))
        cap.channels.add(transport='whep',port=8080,endpoint='/'+ident+'/whep')
    projected = pb.Description.FromString(raw.SerializeToString())
    with patch.object(rap_discovery.grpc,'insecure_channel',side_effect=AssertionError('no fallback RPC')):
        result=rap_discovery.native_description({'id':'native','motion_addr':'host:1'},projected,native=raw)
    assert [c['label'] for c in result['cameras']]==['左侧外部相机','左腕相机','右侧外部相机']
    assert result['cameras'][-1]['whep_url']=='http://host:8080/camera.exterior1/whep'


def test_legacy_camera_description_without_device_semantics_is_still_readable():
    raw=pb.Description(protocol_version='3',runtime_id='legacy-camera-view')
    raw.devices.add(instance_id='camera.front',type='camera')
    cap=raw.capabilities.add(instance_id='camera.front',capability='rgb',definition=pb.CapabilityDefinition(
        kind='observation',profile='rap://vision/rgb-image/v1',summary='Legacy front camera'))
    cap.channels.add(transport='whep',port=8080,endpoint='/front/whep')
    cameras=rap_discovery.normalize_cameras({'motion_addr':'host:1'},raw,
        profiles={'rap://vision/rgb-image/v1'})
    assert cameras[0]['whep_url']=='http://host:8080/front/whep'
    assert cameras[0]['label']=='Legacy front camera'
    assert 'display_label' not in cameras[0]
