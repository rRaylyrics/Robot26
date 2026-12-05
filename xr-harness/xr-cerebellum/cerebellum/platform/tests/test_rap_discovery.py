"""Capability-driven platform projection; no hardware or legacy RPC fallback."""
from unittest.mock import patch
from unittest.mock import MagicMock
from types import SimpleNamespace

import grpc
import pytest
from cerebellum_robot.rap_protocol import rap_pb2 as pb
from cerebellum_robot.rap_transport import struct
import rap_discovery


@pytest.mark.parametrize('reset,mode', [(True, 'restart'), (True, 'hot'), (False, 'restart')])
def test_native_environment_catalog_survives_discovery(reset, mode):
    desc = pb.Description(protocol_version='3', runtime_id='native-sim')
    for name in ('description', 'state', *(['reset'] if reset else [])):
        desc.capabilities.add(instance_id='environment', capability=name,
            definition=pb.CapabilityDefinition(profile=f'rap://management/environment/{name}/v3',
                kind='action' if name == 'reset' else 'state'))
    env = dict(tasks=['cup', 'blocks'], current_task='cup', seed_selection=True,
               scene_switch_mode=mode, task_catalog=[dict(id='cup', label='Cups'), dict(id='blocks', label='Blocks')])
    with patch.object(rap_discovery, 'RapTransport') as transport:
        transport.return_value.env_read.return_value = env
        result = rap_discovery.native_description(dict(id='sim', motion_addr='sim:50055'), desc)
    assert result['scenes'] == env['task_catalog'] and result['selected_scene'] == 'cup'
    assert result['scene_switch_mode'] == (mode if reset else 'fixed')
    assert result['scene_seed_available'] == reset
    assert result['capabilities']['reset_available'] == reset
    assert ('Reset' in result['interfaces']) == reset
    if reset:
        assert result['execution']['reset_timeout_s'] == 300
    assert not result['capabilities'].get('reset_before_run', False)
    transport.return_value.env_read.assert_called_once_with('Describe')


def test_native_environment_invalid_catalog_is_rejected():
    desc = pb.Description(protocol_version='3', runtime_id='native-sim')
    desc.capabilities.add(instance_id='environment', capability='description',
        definition=pb.CapabilityDefinition(profile='rap://management/environment/description/v3', kind='state'))
    with patch.object(rap_discovery, 'RapTransport') as transport:
        transport.return_value.env_read.return_value = dict(tasks=['cup'], current_task='cup', task_catalog=[dict(id='other')])
        with pytest.raises(ValueError, match='availability'):
            rap_discovery.native_description(dict(id='sim', motion_addr='sim:50055'), desc)


def test_native_environment_without_endpoint_does_not_attempt_network():
    desc = pb.Description(protocol_version='3', runtime_id='native-sim')
    desc.capabilities.add(instance_id='environment', capability='description',
        definition=pb.CapabilityDefinition(profile='rap://management/environment/description/v3', kind='state'))
    with patch.object(rap_discovery, 'RapTransport') as transport:
        result = rap_discovery.native_description(dict(id='roboverse'), desc)
    assert result['native_view']['runtime_id'] == 'native-sim'
    assert 'scenes' not in result and 'selected_scene' not in result
    transport.assert_not_called()


@pytest.mark.parametrize("transport_name,encoding,field,suffix", [
    ("http", "mjpeg", "mjpeg_url", "/rgb/camera.{name}.mjpg"),
    ("whep", "h264", "whep_url", "/camera.{name}/whep"),
])
def test_rgb_stream_is_read_once_from_declared_capabilities(transport_name, encoding, field, suffix):
    desc = description()
    names = ['front', 'left_wrist', 'right_wrist']
    for name in names:
        desc.capabilities.add(instance_id=f'camera.{name}', capability='rgb_stream',
            definition=pb.CapabilityDefinition(kind='state'))
    frame = pb.DataFrame()
    for name in names:
        frame.samples.add(target=pb.TargetRef(instance_id=f'camera.{name}', capability='rgb_stream'),
            values=struct(dict(url='http://worker:53158' + suffix.format(name=name), transport=transport_name, encoding=encoding)))
    call = MagicMock()
    call.__next__.return_value = frame
    transport = MagicMock()
    transport.state.Read.return_value = call
    cameras = [dict(id=f'camera_{name}') for name in ['front', 'left', 'right']]
    with patch.object(rap_discovery, 'RapTransport', return_value=transport):
        rap_discovery.attach_rgb_streams({'motion_addr': 'worker:53157'}, desc, cameras)
    request = transport.state.Read.call_args.args[0]
    assert request.mode == pb.ONCE and len(request.targets) == 3
    assert all(t.capability == 'rgb_stream' for t in request.targets)
    assert cameras[1][field] == 'http://worker:53158' + suffix.format(name='left_wrist')
    call.cancel.assert_called_once()
    frame.samples[0].values['url'] = 'file:///tmp/foo'
    with patch.object(rap_discovery, 'RapTransport', return_value=transport), pytest.raises(ValueError, match='rgb_stream'):
        rap_discovery.attach_rgb_streams({'motion_addr': 'worker:53157'}, desc, cameras)


def description():
    result = pb.Description(protocol_version="2", runtime_id="test-runtime")
    def add(name, profile, kind, semantics=None, schema=None):
        device, capability = name.rsplit(".", 1)
        return result.capabilities.add(instance_id=device, capability=capability, verification="simulated",
            definition=pb.CapabilityDefinition(profile=f"rap://{profile}/v1", kind=kind,
                semantics=struct(semantics or {}), input=struct(schema or {})))
    for arm in ("slave_left", "slave_right"):
        add(f"{arm}.follow_trajectory", "motion/arm-ee-trajectory", "action", {
            "layout": "xyz_rpy_gripper", "position_unit": "m",
            "angle_unit": "rad", "gripper_unit": "rad", "gripper_range": [-.1, 4],
            "reference_frame": "adapter_robot_base", "pausable": True,
            "required_instances": ["slave_left", "slave_right"]},
            {"properties": {"interpolation": {"maximum": 20}, "steps": {"maxItems": 256}}})
    for arm in ("slave_left", "slave_right"):
        add(f"{arm}.state", "state/arm", "state", {"pose_format": "xyz_xyzw",
            "position_unit": "m", "angle_unit": "rad", "gripper_unit": "rad",
            "reference_frame": "adapter_robot_base"})
    for name in ("front", "left_wrist", "right_wrist"):
        cap = add(f"camera.{name}.rgb", "vision/rgb-image", "observation")
        cap.channels.add(transport="whep", endpoint=f"/live/{name}/whep", port=25938)
    return result


def project(value, **connection):
    with patch.object(rap_discovery.RapTransport, "describe", return_value=value):
        return rap_discovery.describe({"id": "desktop", "motion_addr": "robot:50055", **connection})


def test_projection_uses_native_capabilities_and_reachable_media():
    result = project(description())
    assert result["rpc_service"] == "rap.v2.Motion"
    assert result["execution"]["action_chunk_pause_resume"]
    assert result["cameras"][0]["whep_url"] == "http://robot:25938/live/front/whep"
    assert not result["capabilities"]["joint_zero_available"]
    assert "ReturnHome" not in result["interfaces"]
    assert "Teleoperation" not in result["interfaces"]
    assert len(result["rap_capabilities"]) == 7
    assert project(description(), media_stream_base="https://media.example")['cameras'][0]['whep_url'].startswith('https://media.example/')


@pytest.mark.parametrize('trajectory_version', [1, 2, 3])
def test_desktop_v3_preserves_native_contracts_and_wire_identity(trajectory_version):
    value = description()
    value.protocol_version = '3'
    for cap in value.capabilities:
        old = cap.definition.profile.removeprefix('rap://').removesuffix('/v1')
        role = 'slave' if cap.definition.kind in ('state', 'action') else 'device'
        version = trajectory_version if cap.capability == 'follow_trajectory' else 1
        cap.definition.profile = f'rap://desktop/{old}/{role}/v{version}'
    result = project(value)
    assert result['rpc_service'] == 'rap.v3.RAP'
    assert result['runtime_id'] == value.runtime_id
    assert result['rap_capabilities'][0]['definition']['profile'] == value.capabilities[0].definition.profile
    from data_sources.system0_registry import validate_descriptor
    validate_descriptor(result, 'desktop')
    value.capabilities[0].definition.semantics['position_unit'] = 'cm'
    with pytest.raises(ValueError):
        project(value)


def test_desktop_v3_preview_descriptor_keeps_media_override():
    desc = description()
    desc.capabilities.add(instance_id='camera.front', capability='rgb_stream',
                          definition=pb.CapabilityDefinition(kind='state'))
    frame = pb.DataFrame(samples=[pb.Sample(
        target=pb.TargetRef(instance_id='camera.front', capability='rgb_stream'),
        values=struct(dict(transport='whep', endpoint='/live/1/whep', port=25938,
                           encoding='negotiated by WebRTC', ready=True)))])
    call = MagicMock()
    call.__next__.return_value = frame
    transport = MagicMock()
    transport.state.Read.return_value = call
    cameras = [dict(id='camera_front')]
    with patch.object(rap_discovery, 'RapTransport', return_value=transport):
        rap_discovery.attach_rgb_streams(dict(motion_addr='robot:50055',
                                             media_stream_base='https://media.example'), desc, cameras)
    assert cameras[0]['whep_url'] == 'https://media.example/live/1/whep'
    assert 'encoding' not in cameras[0]
    call.cancel.assert_called_once()


@pytest.mark.parametrize('service,expected', [('rap.v3.RAP', False), ('rap.v2.Motion', True), ('', True)])
def test_dense_rtc_matches_the_executor_wire_contract(service, expected):
    from system0 import dense_rtc_supported
    assert dense_rtc_supported({'descriptor': {'rpc_service': service}}) is expected


def test_state_gripper_range_is_distinct_from_action_guard_bounds():
    value = description()
    for cap in value.capabilities:
        if cap.capability == 'state':
            cap.definition.semantics['gripper_range'] = [0, 4]
    result = project(value)
    assert result['state']['gripper_range'] == [0, 4]
    assert result['action']['gripper_range'] == [-.1, 4]
    from data_sources.system0_registry import validate_descriptor
    validate_descriptor(result, 'desktop')
    result['state']['gripper_range'] = [0, 3]
    with pytest.raises(ValueError, match='bounded feedback'):
        validate_descriptor(result, 'desktop')


def test_single_camera_is_a_valid_execution_contract():
    value = description()
    del value.capabilities[5:7]  # keep camera.front only
    result = project(value)
    assert [camera["id"] for camera in result["cameras"]] == ["camera_front"]
    assert result["cameras"][0]["stream_id"] == "camera_front"
    assert result["media"]["protocol"] == "whep"
    assert result["cameras"][0]["whep_url"] == "http://robot:25938/live/front/whep"


def test_single_unnamed_camera_defaults_to_front():
    value = description()
    del value.capabilities[5:7]
    value.capabilities[4].instance_id = "camera.webcam"
    result = project(value)
    assert [camera["id"] for camera in result["cameras"]] == ["camera_front"]
    assert result["cameras"][0]["stream_id"] == "camera_front"


@pytest.mark.parametrize("target,key,value", [(0,"position_unit","mm"), (0,"angle_unit","degree"),
    (0,"gripper_unit","normalized"), (2,"pose_format","xyz_wxyz"), (2,"reference_frame","world")])
def test_incompatible_units_or_frames_fail_closed(target, key, value):
    response = description()
    response.capabilities[target].definition.semantics[key] = value
    with pytest.raises(ValueError): project(response)


def test_wrong_kind_and_duplicate_identity_fail_closed():
    value = description()
    value.capabilities[2].definition.kind = "action"
    with pytest.raises(ValueError): project(value)
    value = description()
    value.capabilities.add().CopyFrom(value.capabilities[0])
    with pytest.raises(ValueError): project(value)


def test_optional_motion_requires_its_declared_profile():
    value = description()
    arms = ["master_left", "master_right", "slave_left", "slave_right"]
    for arm in arms:
        value.capabilities.add(instance_id=arm, capability="return_home",
            definition=pb.CapabilityDefinition(kind="action", profile="rap://motion/arm-home/v1",
                semantics=struct({"target_groups": [arms[:2], arms[2:], arms]})))
    assert "ReturnHome" in project(value)["interfaces"]
    value.capabilities[-1].definition.profile = "rap://unrelated/v1"
    with pytest.raises(ValueError): project(value)


@pytest.mark.parametrize("change", ["missing_arm", "wrong_group", "different_schema"])
def test_synchronized_motion_requires_complete_matching_contracts(change):
    value = description()
    if change == "missing_arm":
        del value.capabilities[1]
    elif change == "wrong_group":
        value.capabilities[1].definition.semantics["required_instances"] = ["slave_right"]
    else:
        value.capabilities[1].definition.input["properties"] = {}
    with pytest.raises(ValueError):
        project(value)


def test_discovery_requires_both_individual_arm_states():
    value = description()
    value.capabilities[3].definition.profile = "rap://state/dual-arm/v1"
    with pytest.raises(ValueError):
        project(value)
    value = description()
    del value.capabilities[3]
    with pytest.raises(ValueError):
        project(value)


def test_same_describe_contract_routes_vla_for_any_connection_id():
    from domains import system0

    option = {"id": "wallx", "system0_ids": ["dual-arm-master-slave"], "preset": "wallx-dual-arm"}
    profiles = {key: {"descriptor": project(description(), id=key)}
                for key in ("dual-arm-master-slave", "rap-new-desktop2")}
    server = SimpleNamespace(SYSTEM0_BY_ID=profiles, SYSTEM0_REGISTRY=SimpleNamespace(errors={}),
        _vla_backends=lambda: {"default": "wallx", "options": [option]},
        _vla_supports_system0=system0._vla_supports_system0,
        _system0_vla_options=system0._system0_vla_options)
    with patch.object(system0, "_srv", return_value=server):
        for key in profiles:
            assert system0._system0_vla_backend(key) == "wallx"
        server.SYSTEM0_REGISTRY.errors["rap-new-desktop2"] = "Describe failed"
        assert system0._system0_vla_backend("rap-new-desktop2") == ""
        server.SYSTEM0_REGISTRY.errors.clear()
        profiles["rap-new-desktop2"]["descriptor"] = {"rpc_service": "rap.v2.State", "kind": "input"}
        assert system0._system0_vla_backend("rap-new-desktop2") == ""


@pytest.mark.parametrize("option", [
    {}, {"preset": "wallx-dual-arm"},
    {"profile": {"state": {"pose": "quat_xyzw"}, "views": [{"key": "front", "source": "camera_front"}]}},
    {"profile": {"views": [{"key": "initial", "source": "task_first_frame"}], "task_first_frame": {"enabled": True}}},
])
def test_vla_matches_supported_state_action_and_camera_contract(option):
    assert rap_discovery.supports_vla(project(description()), option)


@pytest.mark.parametrize("option", [
    {"transport": "unsupported"}, {"preset": "unknown"},
    {"profile": {"state": {"format": "joint20"}}},
    {"profile": {"response": {"layout": "joint20"}}},
    {"profile": {"views": [{"key": "external", "source": "camera_external"}]}},
    {"profile": {"task_first_frame": {"enabled": True, "source": "camera_external"}}},
    {"profile": {"views": [{"key": "initial", "source": "task_first_frame"}]}},
])
def test_vla_rejects_unsupported_model_requirements(option):
    assert not rap_discovery.supports_vla(project(description()), option)


def test_neutral_input_discovery_keeps_actions_and_device_tree():
    from google.protobuf.json_format import ParseDict
    from cerebellum.platform.tests.test_system0_requirements import neutral_descriptor
    import system0_requirements
    desc = neutral_descriptor()
    response = ParseDict({"protocol_version": "2", "runtime_id": "neutral",
                          "capabilities": desc["rap_capabilities"], "devices": desc["rap_devices"]}, pb.Description())
    with patch.object(rap_discovery.RapTransport, "describe", return_value=response):
        result = rap_discovery.describe_input({"id": "neutral", "motion_addr": "robot:50055"})
    assert result["kind"] == "input"  # No unrelated VLA contract is granted.
    assert len(result["rap_capabilities"]) == len(desc["rap_capabilities"])
    assert system0_requirements.match(result, "slave")["ok"]
    assert system0_requirements.gripper_supported(result)


def test_native_pose_contract_is_per_arm_metadata_not_a_shared_wire_layout():
    value = description()
    for index, cap in enumerate(value.capabilities[:2]):
        cap.definition.semantics.update({"native_pose_contract": {
            "source": f"/vendor/{cap.instance_id}.yml", "sha256": str(index)*64,
            "end_pose_lower": [-5-index]*3+[-1]*4}})
    projected = project(value)
    assert projected["kind"] != "input"
    contracts = [cap["definition"]["semantics"]["native_pose_contract"]
                 for cap in projected["rap_capabilities"][:2]]
    assert contracts[0]["source"] != contracts[1]["source"]
    assert contracts[0]["end_pose_lower"] != contracts[1]["end_pose_lower"]


def test_dense_rtc_v3_requires_load_ack_on_both_execution_arms():
    from system0 import dense_rtc_supported
    descriptor = {'rpc_service': 'rap.v3.RAP', 'rap_capabilities': []}
    for arm in ('slave_left', 'slave_right'):
        descriptor['rap_capabilities'].append(dict(instance_id=arm, capability='follow_trajectory',
            definition=dict(semantics={'dense_rtc': dict(version=1, prefix_unit='control_ticks', load_ack='chunk_loaded')})))
    assert dense_rtc_supported({'descriptor': descriptor})
    descriptor['rap_capabilities'][-1]['definition']['semantics']['dense_rtc'].pop('load_ack')
    assert not dense_rtc_supported({'descriptor': descriptor})


def test_dense_rtc_uses_declared_native_sides_instead_of_desktop_ids():
    from system0 import dense_rtc_supported
    descriptor = {'rpc_service': 'rap.v3.RAP', 'rap_devices': [], 'rap_capabilities': []}
    for ident, side in [('vendor-arm-a', 'left'), ('vendor-arm-b', 'right')]:
        descriptor['rap_devices'].append(dict(instance_id=ident,type='arm',semantics=dict(side=side)))
        descriptor['rap_capabilities'].extend([
            dict(instance_id=ident,capability='state',definition=dict(kind='state')),
            dict(instance_id=ident,capability='follow_trajectory',definition=dict(kind='action',
                semantics={'dense_rtc':dict(version=1,prefix_unit='control_ticks',load_ack='chunk_loaded')}))])
    assert dense_rtc_supported({'descriptor': descriptor})
    descriptor['rap_devices'][1]['semantics']['side']='left'
    assert not dense_rtc_supported({'descriptor': descriptor})


def test_ready_native_stream_channel_is_used_without_reverting_to_old_mjpeg_value():
    from unittest.mock import MagicMock
    value = pb.Description(protocol_version='3', runtime_id='native-g')
    for name, slot in [('camera.front', 'primary_front_view'), ('camera.wrist1', 'left_wrist_view'),
                       ('camera.wrist2', 'right_wrist_view')]:
        cap = value.capabilities.add(instance_id=name, capability='rgb_stream')
        cap.definition.kind = 'state'
        cap.definition.semantics.update({'view': slot})
        cap.channels.add(transport='whep', endpoint=f'http://sim:19580/rap/g/{name}/whep', encoding='h264')
    cameras = [{'id': i} for i in ('camera_front', 'camera_left', 'camera_right')]
    transport = MagicMock()
    with patch.object(rap_discovery, 'RapTransport', return_value=transport):
        rap_discovery.attach_rgb_streams({'motion_addr': 'sim:19600'}, value, cameras)
    assert cameras[0]['whep_url'] == 'http://sim:19580/rap/g/camera.front/whep'
    assert cameras[1]['whep_url'].endswith('/camera.wrist1/whep')
    transport.state.Read.assert_not_called()


def test_dormant_preview_does_not_block_rap_rgb_discovery():
    class Dormant(grpc.RpcError):
        def code(self):
            return grpc.StatusCode.UNAVAILABLE

    desc = description()
    for cap in desc.capabilities:
        cap.ClearField('channels')
    desc.capabilities.add(instance_id='camera.front', capability='rgb_stream',
                          definition=pb.CapabilityDefinition(kind='state'))
    call = MagicMock()
    call.__next__.side_effect = Dormant()
    transport = MagicMock()
    transport.state.Read.return_value = call
    with patch.object(rap_discovery, 'RapTransport', return_value=transport):
        cameras = rap_discovery.normalize_cameras({'motion_addr': 'sim:19600'}, desc,
                                                   profiles={'rap://vision/rgb-image/v1'})
    assert {camera['id'] for camera in cameras} == {'camera_front', 'camera_left', 'camera_right'}
    assert not any('whep_url' in camera for camera in cameras)
    call.cancel.assert_called_once()


def readonly_desktop_descriptions():
    from cerebellum_robot.rap_v3_protocol import rap_pb2 as v3
    from google.protobuf.json_format import MessageToDict, ParseDict
    value = description()
    value.protocol_version = '3'
    readable = [cap for cap in value.capabilities if cap.definition.kind != 'action']
    del value.capabilities[:]
    value.capabilities.extend(readable)
    native = v3.Description(protocol_version='3', runtime_id=value.runtime_id)
    for cap in value.capabilities:
        copied = native.capabilities.add(instance_id=cap.instance_id, capability=cap.capability)
        ParseDict(MessageToDict(cap.definition, preserving_proto_field_name=True), copied.definition)
        copied.definition.access = 'read'
        for channel in cap.channels:
            ParseDict(MessageToDict(channel, preserving_proto_field_name=True), copied.channels.add())
    return value, native


def test_explicit_readonly_desktop_is_discoverable_without_motion_contract():
    value, native = readonly_desktop_descriptions()
    result = rap_discovery._map_description(
        {'id':'desktop', 'motion_addr':'robot:50055'}, value, native=native)
    assert result['kind'] == 'input'
    assert result['runtime_id'] == value.runtime_id
    assert len(result['rap_capabilities']) == 5
    assert len(result['cameras']) == 3
    assert 'ExecuteActionChunk' not in result['interfaces']
    assert not result['capabilities']['joint_zero_available']
    assert not rap_discovery.supports_vla(result, {})
    from data_sources.system0_registry import validate_descriptor
    validate_descriptor(result, 'desktop')


@pytest.mark.parametrize('access', ['write', '', None])
def test_incomplete_desktop_not_rescued_by_readonly_discovery(access):
    value, native = readonly_desktop_descriptions()
    if access is None:
        native = None
    else:
        native.capabilities[0].definition.access = access
    with pytest.raises(ValueError, match='follow_trajectory'):
        rap_discovery._map_description(
            {'id':'desktop', 'motion_addr':'robot:50055'}, value, native=native)


@pytest.mark.parametrize('frozen', [False, True])
def test_model_selection_checks_frame_and_gripper_in_legacy_and_pinned_paths(frozen):
    """A stale Desktop selection must not feed radians to a normalized target."""
    import copy
    from domains import system0
    from data_sources.run_source import _freeze

    desktop = project(description())
    normalized = copy.deepcopy(desktop)
    caps = []
    for side in ['left', 'right']:
        caps.append({'instance_id': side, 'capability': 'follow_trajectory',
            'parameters': {'policy_init_ee_pose_supported': True,
                           'gripper_closed': 0, 'gripper_open': 1.89},
            'definition': {'input': {'properties': {'cmd_frame': {'enum': ['init_ee_pose']}}},
                'semantics': {'gripper_normalization': (
                    'official normalized gripper target: 0 closed, 1 open; '
                    'the official action manager maps it to its raw joint range')}}})
    normalized['native_view'] = {'protocol_version': '3',
        'devices': [{'instance_id': side, 'type': 'arm'} for side in ['left', 'right']],
        'capabilities': caps}
    if frozen:
        normalized['native_view'] = _freeze(normalized['native_view'])
    options = [{'id': 'original-checkpoint', 'uri':'ws://example.test/model'}, {'id': 'calibrated-checkpoint', 'uri':'ws://example.test/model', 'profile': {
        'pose_reference': 'init_ee_pose', 'gripper_convention': 'native',
        'gripper_calibration': {'encoding': 'linear_opening', 'direction': 'positive_opens',
            'arms': [{'closed': -.9, 'open': .9}, {'closed': -.7, 'open': .7}]}}}]
    profiles = {'normalized-device': {'descriptor': normalized},
                'native-device': {'descriptor': desktop}}
    host = SimpleNamespace(_active={}, _system0={}, SYSTEM0_BY_ID=profiles,
        SYSTEM0_REGISTRY=SimpleNamespace(errors={}),
        _vla_backends=lambda: {'options': options, 'default': 'original-checkpoint'},
        _vla_supports_system0=system0._vla_supports_system0,
        _system0_vla_options=system0._system0_vla_options)
    with patch.object(system0, '_srv', return_value=host):
        assert not rap_discovery.supports_vla(normalized, options[0])
        assert rap_discovery.supports_vla(normalized, options[1])
        for kwargs in [{}, {'profile': profiles['normalized-device']}]:
            assert system0._system0_vla_backend('normalized-device', 'original-checkpoint', **kwargs) == 'calibrated-checkpoint'
        assert system0._system0_vla_backend('native-device', 'original-checkpoint') == 'original-checkpoint'
        assert not rap_discovery.supports_vla(desktop, options[1])
        host._vla_backends = lambda: {'options': [options[0]], 'default': options[0]['id']}
        assert system0._system0_vla_backend('normalized-device', 'original-checkpoint') == ''
